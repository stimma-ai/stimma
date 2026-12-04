<template>
  <!-- No LLM source configured at all = the user opted out of LLM features:
       this whole surface renders nothing (ToolView also hides the dock).
       A configured-but-broken LLM keeps the normal composer — sends fail
       loudly with a remedy CTA instead of the UI changing shape. -->
  <div v-if="!llmUnconfigured" class="relative">
    <!-- Conversation panel (agent) — shows the real exchange + tool calls -->
    <div v-if="showDebug && agent" class="mb-3 bg-surface-overlay border border-surface-raised rounded-lg overflow-hidden">
      <div class="max-h-80 overflow-y-auto p-3 space-y-2 select-text">
        <div v-if="agentDebugEntries.length === 0 && debugHistory.length === 0" class="text-xs text-content-muted italic py-4 text-center">
          Send a message to see the conversation
        </div>
        <div
          v-for="entry in agentDebugEntries"
          :key="entry.id"
          :class="[
            'p-2.5 rounded-lg text-xs',
            entry.role === 'user'
              ? 'bg-blue-500/10 border border-blue-500/20'
              : entry.role === 'tool'
                ? 'bg-surface-raised border border-surface-raised'
                : 'bg-purple-500/10 border border-purple-500/20'
          ]"
        >
          <div :class="[
            'text-[10px] font-medium mb-1.5',
            entry.role === 'user' ? 'text-blue-500' : entry.role === 'tool' ? 'text-content-muted' : 'text-purple-500 dark:text-purple-400'
          ]">
            {{ entry.role === 'user' ? '→ You' : entry.role === 'tool' ? '⚙ Tool result' : '✦ Assistant' }}
          </div>
          <!-- Thinking trace (collapsed by default) -->
          <details v-if="entry.thinking" class="mb-1.5 group/think">
            <summary class="cursor-pointer select-none text-[10px] font-medium text-content-muted hover:text-content-secondary flex items-center gap-1">
              <LightBulbIcon class="w-3 h-3" />
              <span>Thinking</span>
            </summary>
            <div class="mt-1 pl-3 border-l-2 border-edge-subtle text-content-muted whitespace-pre-wrap font-mono text-[10px] leading-relaxed break-words italic">{{ entry.thinking }}</div>
          </details>
          <!-- Tool calls the assistant made -->
          <div v-if="entry.toolCalls.length" class="mb-1.5 space-y-1">
            <div
              v-for="(tc, ti) in entry.toolCalls"
              :key="ti"
              class="px-2 py-1 rounded bg-purple-500/10 border border-purple-500/20 font-mono text-[10px] text-purple-600 dark:text-purple-300 break-all"
            >
              {{ tc.name }}({{ prettyArgs(tc.args) }})
            </div>
          </div>
          <div v-if="entry.text" class="text-content-secondary whitespace-pre-wrap font-mono text-[11px] leading-relaxed break-words">{{ entry.text }}</div>
        </div>

        <!-- Prompt-only edits (no page agent) use the single-shot /enhance
             path, not the agent loop, so they're logged separately. -->
        <template v-if="debugHistory.length">
          <div class="pt-1 text-ctl font-semibold text-content-secondary">Quick edits</div>
          <div
            v-for="entry in debugHistory"
            :key="'legacy-' + entry.id"
            :class="[
              'p-2.5 rounded-lg text-xs',
              entry.type === 'request'
                ? 'bg-blue-500/10 border border-blue-500/20'
                : 'bg-green-500/10 border border-green-500/20'
            ]"
          >
            <div :class="[
              'text-[10px] font-medium mb-1.5',
              entry.type === 'request' ? 'text-blue-500' : 'text-green-600 dark:text-green-500'
            ]">
              {{ entry.type === 'request' ? '→ Request' : '← Response' }}
            </div>
            <div v-if="entry.status" :class="[
              'mb-1.5 px-2 py-1 rounded text-[10px] font-medium',
              entry.status.startsWith('✓') ? 'bg-green-500/10 text-green-600 dark:text-green-500' : 'bg-red-500/10 text-red-500'
            ]">{{ entry.status }}</div>
            <div class="text-content-secondary whitespace-pre-wrap font-mono text-[11px] leading-relaxed break-words">{{ entry.content }}</div>
          </div>
        </template>
      </div>
      <div class="px-3 py-2 border-t border-surface-raised flex justify-end gap-3">
        <button
          v-if="debugHistory.length"
          @click="debugHistory = []"
          class="text-[10px] text-content-muted hover:text-red-500 transition-colors"
        >
          Clear quick edits
        </button>
        <button
          v-if="agent"
          @click="agent.clearHistory()"
          class="text-[10px] text-content-muted hover:text-red-500 transition-colors"
        >
          Clear conversation
        </button>
      </div>
    </div>

    <!-- Debug Panel (standalone, prompt-only) - shows actual requests/responses -->
    <div v-else-if="showDebug" class="mb-3 bg-surface-overlay border border-surface-raised rounded-lg overflow-hidden">
      <div class="max-h-80 overflow-y-auto p-3 space-y-3 select-text">
        <div v-if="debugHistory.length === 0" class="text-xs text-content-muted italic py-4 text-center">
          Start enhancing to see requests/responses
        </div>
        <div
          v-for="entry in debugHistory"
          :key="entry.id"
          :class="[
            'p-2.5 rounded-lg text-xs relative group',
            entry.type === 'request'
              ? 'bg-blue-500/10 border border-blue-500/20'
              : 'bg-green-500/10 border border-green-500/20'
          ]"
        >
          <div class="flex items-center justify-between mb-1.5">
            <span :class="[
              'text-[10px] font-medium',
              entry.type === 'request' ? 'text-blue-500' : 'text-green-500'
            ]">
              {{ entry.type === 'request' ? '→ Request' : '← Response' }}
            </span>
            <button
              @click="deleteDebugEntry(entry.id)"
              class="opacity-0 group-hover:opacity-100 text-content-muted hover:text-red-500 transition-all p-0.5"
              title="Delete this entry"
            >
              <svg class="w-3 h-3" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M6 18L18 6M6 6l12 12" />
              </svg>
            </button>
          </div>

          <div v-if="entry.verbatimSegments && entry.verbatimSegments.length > 0" class="mb-2 p-1.5 bg-purple-500/10 rounded border border-purple-500/20">
            <div class="text-[10px] text-purple-500 font-medium mb-1">Verbatim substitutions:</div>
            <div v-for="seg in entry.verbatimSegments" :key="seg.placeholder" class="text-[10px] text-purple-500 font-mono">
              {{ seg.placeholder }} ← [{{ seg.original }}]
            </div>
          </div>

          <div v-if="entry.status" :class="[
            'mb-2 px-2 py-1 rounded text-[10px] font-medium',
            entry.status.startsWith('✓') ? 'bg-green-500/10 text-green-500 border border-green-500/20' : 'bg-red-500/10 text-red-500 border border-red-500/20'
          ]">
            {{ entry.status }}
          </div>

          <div class="text-content-secondary whitespace-pre-wrap font-mono text-[11px] leading-relaxed">{{ entry.content }}</div>
        </div>
      </div>
      <div class="px-3 py-2 border-t border-surface-raised flex justify-end">
        <button
          @click="resetConversation"
          class="text-[10px] text-content-muted hover:text-red-500 transition-colors"
        >
          Clear all
        </button>
      </div>
    </div>

    <!-- Wrap panel of transient agent receipts. Sits ABOVE the input so new
         nuggets grow upward into the page rather than shoving the box down.
         Newest is inserted at the front (left); each chip fades on its own
         timer. These are terse confirmations of what the agent did, not a
         back-and-forth transcript. -->
    <template v-if="agent">
      <!-- Height shell: the row appears, disappears and re-wraps as chips come
           and go, and the dock card resizes around it. Tween the measured
           height so the card grows and shrinks instead of snapping. -->
      <div
        class="overflow-hidden transition-[height] duration-200 ease-out motion-reduce:transition-none"
        :style="{ height: flashRowHeight }"
      >
      <div ref="flashRowRef" class="pb-2">
      <TransitionGroup
        tag="div"
        class="flex flex-wrap items-start gap-1"
        enter-active-class="transition duration-200 ease-out"
        enter-from-class="opacity-0 -translate-x-1"
        leave-active-class="transition duration-[600ms] ease-in"
        leave-to-class="opacity-0"
        move-class="transition-transform duration-200"
      >
        <div
          v-for="f in agentFlashes"
          :key="f.id"
          class="flex max-w-full items-center gap-1.5 rounded-full border bg-surface px-2.5 py-1 text-xs"
          :class="f.kind === 'error'
            ? 'border-red-500/30 text-red-700 dark:text-red-300'
            : 'border-purple-500/30 text-purple-700 dark:text-purple-200'"
        >
          <SparklesIcon v-if="f.kind === 'reply'" class="h-3 w-3 flex-shrink-0 text-purple-500 dark:text-purple-400" />
          <span class="whitespace-pre-wrap leading-snug">{{ f.text }}</span>
          <PromptAgentThumbButtons
            v-if="f.kind === 'reply'"
            :package-source="collectPromptAgentConversation"
          />
          <!-- Remedy sits beside the error, not inside its text. -->
          <button
            v-if="isInsufficientBalanceCode(f.code)"
            @click.stop="connectStimmaCloud"
            :disabled="cloudConnecting"
            class="flex-shrink-0 rounded-full px-2 py-0.5 text-[11px] font-medium stimma-cloud-text border border-current/20 hover:border-current/40 transition-colors"
          >
            {{ cloudConnecting ? 'Opening…' : isAuthenticated ? 'Add credits' : 'Connect AI' }}
          </button>
          <button
            v-else-if="isLlmSetupCode(f.code)"
            @click.stop="openChatModelSettings"
            class="flex-shrink-0 rounded-full px-2 py-0.5 text-[11px] font-medium border border-current/20 hover:border-current/40 transition-colors"
          >
            Connect AI
          </button>
          <!-- Dev mode: copy the failed step's full LLM trace for a bug report -->
          <button
            v-if="f.kind === 'error' && devModeRef && agentDebugTrace"
            @click.stop="copyAgentTrace"
            class="p-0.5 rounded flex-shrink-0 text-content-muted hover:text-purple-500 hover:bg-purple-500/10 transition-colors"
            :title="agentTraceCopied ? 'Copied!' : 'Copy LLM trace for bug report'"
          >
            <CheckIcon v-if="agentTraceCopied" class="w-3.5 h-3.5 text-green-500" />
            <BugAntIcon v-else class="w-3.5 h-3.5" />
          </button>
        </div>
      </TransitionGroup>
      </div>
      </div>
    </template>

    <!-- Per-tool settings drawer (toggled by the wrench in the toolbar below):
         Instructions (the user's standing guidance) + Memory (durable facts the
         agent records). Both co-edited by user + agent; ride the tool and any
         preset saved from it. Expands upward above the input with a height tween. -->
    <div
      v-if="agent"
      class="overflow-hidden transition-all duration-300 ease-out"
      :class="showSettings ? 'max-h-[640px] opacity-100 mb-2.5' : 'max-h-0 opacity-0 mb-0'"
    >
      <div class="bg-surface-overlay border border-edge rounded-lg p-3.5">
        <div class="flex items-center mb-3">
          <span class="text-ctl font-semibold text-content-secondary">Agent settings</span>
          <button
            @click="showSettings = false"
            class="ml-auto w-6 h-6 flex items-center justify-center rounded text-content-muted hover:text-content-secondary hover:bg-overlay-light transition-colors"
            title="Close"
          >
            <ChevronUpIcon class="w-4 h-4" />
          </button>
        </div>

        <!-- Instructions -->
        <div>
          <label class="block text-xs font-medium text-content-tertiary mb-1.5">Instructions</label>
          <textarea v-no-autocorrect
            v-model="instructionsText"
            rows="3"
            placeholder="Standing guidance for this tool — e.g. prefer portrait framing, keep skin texture realistic, avoid harsh lighting."
            class="w-full bg-field border-0 rounded-md text-content text-xs px-3 py-2 focus:outline-none focus:ring-1 focus:ring-accent/40 resize-y font-sans leading-relaxed"
          ></textarea>
        </div>
      </div>
    </div>

    <!-- Feedback input box, in the shared composer grammar (ChatInputBox): one
         fill, no hairline. One shape in every state, so no control moves under
         the pointer: wide, one row of label, field, utilities and Send, with the
         field growing as it wraps; narrow, the field above the controls. -->
    <div class="@container bg-surface rounded-md">
    <div
      class="grid grid-cols-[1fr_auto] [grid-template-areas:'text_text'_'utils_send'] bg-field rounded-md overflow-hidden focus-within:ring-1 focus-within:ring-inset focus-within:ring-accent/40 @[480px]:grid-cols-[auto_1fr_auto_auto] @[480px]:items-end @[480px]:[grid-template-areas:'label_text_utils_send']"
      data-testid="agent-dock"
    >
      <span class="hidden @[480px]:inline-flex [grid-area:label] h-10 items-center gap-1.5 pl-3 text-content-secondary">
        <AgentIcon class="h-icon-nav w-icon-nav" />
        <span class="text-ctl font-medium">Agent</span>
      </span>
      <textarea v-no-autocorrect
        ref="feedbackInput"
        v-model="feedbackText"
        rows="1"
        @input="autoResizeFeedback"
        @keydown.enter.exact.prevent="enhance"
        @keydown.enter.shift.exact.prevent="insertFeedbackNewline"
        @keydown.up="onHistoryKey($event, historyUp)"
        @keydown.down="onHistoryKey($event, historyDown)"
        @keydown="voiceBtn?.handleInputKeydown($event)"
        @keyup="voiceBtn?.handleInputKeyup($event)"
        :placeholder="inputPlaceholder"
        class="[grid-area:text] w-full min-w-0 bg-transparent text-content text-sm px-4 pt-3 pb-1 focus:outline-none font-sans resize-none block max-h-40 overflow-y-auto @[480px]:px-2 @[480px]:py-2.5"
      />

      <!-- Utilities, grouped at the trailing edge -->
      <div class="[grid-area:utils] flex items-center gap-0.5 pl-2.5 pb-2 pt-2 @[480px]:h-10 @[480px]:p-0 @[480px]:pr-1">
          <button
            @click="undo"
            :disabled="!canUndo()"
            class="w-8 h-8 flex items-center justify-center rounded-full text-content-muted hover:text-content-secondary hover:bg-overlay-light transition-colors disabled:opacity-30 disabled:hover:bg-transparent disabled:hover:text-content-muted"
            title="Undo"
          >
            <ArrowUturnLeftIcon class="w-4 h-4" />
          </button>
          <button
            @click="redo"
            :disabled="!canRedo()"
            class="w-8 h-8 flex items-center justify-center rounded-full text-content-muted hover:text-content-secondary hover:bg-overlay-light transition-colors disabled:opacity-30 disabled:hover:bg-transparent disabled:hover:text-content-muted"
            title="Redo"
          >
            <ArrowUturnRightIcon class="w-4 h-4" />
          </button>
        <VoiceInputButton ref="voiceBtn" icon-class="w-4 h-4" :get-text="getFeedbackText" :set-text="setFeedbackText" :focus="focusFeedback" surface="prompt_agent" />
        <!-- Agent settings (Instructions) — expands the drawer above. -->
        <button
          v-if="agent"
          @click="showSettings = !showSettings"
          class="w-8 h-8 flex items-center justify-center rounded-lg transition-colors"
          :class="showSettings ? 'text-blue-500 bg-blue-500/20 hover:bg-blue-500/30' : 'text-content-muted hover:text-content-secondary hover:bg-overlay-light'"
          title="Agent settings — Instructions"
        >
          <WrenchIcon class="w-4 h-4" />
        </button>
        <!-- Active skills — skills targeting this tool feed the agent automatically. -->
        <SkillsMenuButton v-if="agent" :skills="activeSkills" mode="view" />
        <!-- Conversation history (dev mode only) -->
        <button
          v-if="devModeRef"
          @click="showDebug = !showDebug"
          class="w-8 h-8 flex items-center justify-center rounded-lg transition-colors"
          :class="showDebug ? 'text-purple-500 bg-purple-500/10' : 'text-content-muted hover:text-purple-500 hover:bg-purple-500/10'"
          title="Show conversation history"
        >
          <BugAntIcon class="w-4 h-4" />
        </button>
      </div>

      <SendButton
        class="[grid-area:send] mr-2.5 mb-2 mt-2 @[480px]:my-1 @[480px]:mr-1.5"
        :icon="feedbackBusy() ? 'stop' : 'send'"
        :disabled="feedbackBusy() || !feedbackText.trim()"
        :title="feedbackBusy() ? 'Working…' : 'Send'"
        @click="enhance"
      />
    </div>
    </div>

    <div v-if="error" class="mt-2 flex w-fit items-center gap-2 rounded-md bg-surface px-2 py-1">
      <p class="text-xs text-red-500">{{ error }}</p>
      <button
        v-if="isInsufficientBalanceCode(errorCode)"
        @click="connectStimmaCloud"
        :disabled="cloudConnecting"
        class="flex-shrink-0 rounded-full px-2 py-0.5 text-[11px] font-medium stimma-cloud-text border border-current/20 hover:border-current/40 transition-colors"
      >
        {{ cloudConnecting ? 'Opening…' : isAuthenticated ? 'Add credits' : 'Connect AI' }}
      </button>
      <button
        v-else-if="isLlmSetupCode(errorCode)"
        @click="openChatModelSettings"
        class="flex-shrink-0 rounded-full px-2 py-0.5 text-[11px] font-medium border border-current/20 hover:border-current/40 transition-colors"
      >
        Connect AI
      </button>
    </div>

  </div>
</template>

<script setup lang="ts">
import { useViewport } from '../../composables/useViewport'
import { ref, watch, nextTick, onMounted, onUnmounted, inject, computed } from 'vue'
import type { PromptEditorAgent } from '../../composables/promptEditorAgentKey'
import { PROMPT_EDITOR_AGENT_KEY } from '../../composables/promptEditorAgentKey'
import type { PromptEditorHandle } from '../../composables/promptEditorHandle'
import { SparklesIcon, ArrowUturnLeftIcon, ArrowUturnRightIcon, BugAntIcon, LightBulbIcon } from '@heroicons/vue/24/solid'
import { WrenchIcon, ChevronUpIcon, CheckIcon } from '@heroicons/vue/24/outline'
import AgentIcon from '../icons/AgentIcon.vue'
import { copyToClipboard } from '../../utils/clipboard'
import { insertNewlineAtCaret } from '../../utils/textInput'
import axios from 'axios'
import { newSessionId } from '../../composables/usePromptMiniAgent'
import { useTelemetry } from '../../composables/useTelemetry'
import { extractVerbatim, restoreVerbatim, verifyVerbatimPreserved } from '../../utils/promptProcessor'
import VoiceInputButton from '../voice/VoiceInputButton.vue'
import SkillsMenuButton from '../chat/SkillsMenuButton.vue'
import SendButton from '../ui/SendButton.vue'
import { devModeRef } from '../../appConfig'
import { isInsufficientBalanceCode, isLlmSetupCode } from '../../utils/llmErrorCodes'
import PromptAgentThumbButtons from '@stimma/prompt-agent-thumb-buttons'
import { useAuth } from '../../composables/useAuth'
import { useCloudAccount } from '../../composables/useCloudAccount'
import { useAgentModelAvailability } from '../../composables/useAgentModelAvailability'
import { isDesktop } from '../../apiConfig'

const { allowsAutofocus } = useViewport()

interface Message {
  role: 'user' | 'assistant'
  content: string
}

// Debug history entry - shows exactly what was sent/received
interface DebugEntry {
  id: number
  type: 'request' | 'response'
  content: string
  verbatimSegments?: { placeholder: string; original: string }[]
  status?: string
  timestamp: Date
}

interface Props {
  /**
   * Handle to the prompt editor this chat drives in prompt-only mode. Absent
   * (null) for a tools-only chat (e.g. a ToolView tool with no prompt input).
   */
  editor?: PromptEditorHandle | null
  /** Current prompt text. */
  prompt?: string
  /** Whether a prompt editor is wired in (enables prompt edits). */
  hasPrompt?: boolean
  /** Placeholder for the feedback input. */
  placeholder?: string
  /** Per-tool Instructions — standing guidance, co-edited by user + agent. */
  instructions?: string
  /** Skills auto-activated for this tool (by task_type match) — shown as an indicator. */
  activeSkills?: Array<{ qualified_name: string; display_name: string; description?: string }>
  /** Project this editor is scoped to, so its model override applies. */
  projectId?: number | null
}

const props = withDefaults(defineProps<Props>(), {
  editor: null,
  prompt: '',
  hasPrompt: false,
  placeholder: '',
  instructions: '',
  activeSkills: () => [],
  projectId: null,
})

const emit = defineEmits<{
  (e: 'update:prompt', value: string): void
  (e: 'update:instructions', value: string): void
}>()

// Writable proxy for the per-tool Instructions panel. Edits flow up via v-model
// so they land in the tool's working state (and any preset saved from it); the
// agent edits the same field through set/edit_instructions.
const instructionsText = computed({
  get: () => props.instructions ?? '',
  set: (v: string) => emit('update:instructions', v),
})
// Settings drawer (wrench toggle) holds Instructions.
// Collapsed by default — an occasional field.
const showSettings = ref(false)
const { llmUnconfigured, checkAgentModels } = useAgentModelAvailability()
const { isAuthenticated } = useAuth()
const { cloudBaseUrl, ensureCloudBaseUrl } = useCloudAccount()
void checkAgentModels()

// Injected page-wide mini-agent. Present → full-agent mode (drives the whole
// screen via tool calls); absent → prompt-only mode (single-shot /enhance).
const agent = inject<PromptEditorAgent | null>(PROMPT_EDITOR_AGENT_KEY, null)

// Telemetry: prompt_agent_action — UI clicks only, closed enum pinned to the
// actual controls: send | undo | redo | reset.
const { track: trackTelemetry } = useTelemetry()
function trackAction(action: string) {
  trackTelemetry('prompt_agent_action', { action }, 'prompt_agent')
}

function collectPromptAgentConversation() {
  let messages: { role: string; text: string }[]
  if (agent) {
    messages = agent.messages.value.map((m: any) => ({
      role: m.role,
      text: m.content || (m.tool_calls?.length
        ? m.tool_calls.map((tc: any) => `${tc.function.name}(${tc.function.arguments})`).join('\n')
        : ''),
    }))
  } else {
    messages = conversationHistory.value.map((m) => ({ role: m.role, text: m.content }))
  }
  return {
    messages: messages.filter((m) => m.text),
    prompt: props.prompt || '',
    instructions: props.instructions || '',
  }
}

const inputPlaceholder = computed(() => {
  if (props.placeholder) return props.placeholder
  return 'Ask for a change'
})

// --- Prompt write helpers (prompt-only mode) -------------------------------
// In full-agent mode the chat never writes the prompt itself — the agent does
// it through tool calls — so these only fire in prompt-only mode.
function applyPrompt(text: string) {
  emit('update:prompt', text)
  props.editor?.setText(text)
}

// Transient toasts for agent replies/errors. New ones are inserted at the TOP
// and each evaporates on its own timer, so quick back-to-back commands let the
// conversation flow by.
interface AgentFlash { id: number; kind: 'reply' | 'error'; text: string; code?: string | null }
const agentFlashes = ref<AgentFlash[]>([])
let agentFlashSeq = 0
const agentFlashTimers = new Set<ReturnType<typeof setTimeout>>()

function openChatModelSettings() {
  window.dispatchEvent(new CustomEvent('open-settings', { detail: 'ai-services' }))
}

// Measured height of the flash row, driving the shell's height tween. Chips
// leave on their own fade timer, so the row's height has to follow the live
// content (append, wrap to a second line, empty out) rather than a v-if.
const flashRowRef = ref<HTMLElement | null>(null)
const flashRowHeight = ref('0px')
let flashRowObserver: ResizeObserver | null = null

watch(flashRowRef, (el) => {
  flashRowObserver?.disconnect()
  flashRowObserver = null
  if (!el) {
    flashRowHeight.value = '0px'
    return
  }
  flashRowObserver = new ResizeObserver(() => {
    flashRowHeight.value = agentFlashes.value.length === 0 ? '0px' : `${el.offsetHeight}px`
  })
  flashRowObserver.observe(el)
})

watch(() => agentFlashes.value.length, (count) => {
  if (count === 0) flashRowHeight.value = '0px'
})

onUnmounted(() => {
  flashRowObserver?.disconnect()
  flashRowObserver = null
})

function pushAgentFlash(kind: 'reply' | 'error', text: string, ms: number, code: string | null = null) {
  const id = agentFlashSeq++
  agentFlashes.value.unshift({ id, kind, text, code })
  const t = setTimeout(() => {
    agentFlashes.value = agentFlashes.value.filter((f) => f.id !== id)
    agentFlashTimers.delete(t)
  }, ms)
  agentFlashTimers.add(t)
}

if (agent) {
  watch(agent.lastReply, (v) => { if (v) pushAgentFlash('reply', v, 6000) })
  watch(agent.error, (v) => {
    if (!v) return
    // Entitlement errors carry a remedy (add balance) — give them longer to
    // be read/acted on than an ordinary transient agent error.
    const code = agent.errorCode.value
    pushAgentFlash('error', v, isInsufficientBalanceCode(code) ? 20000 : 10000, code)
  })
}

// The debug/conversation panel shows the agent's real exchange when injected
// (user turns, assistant text + tool calls, tool results), falling back to the
// legacy single-shot request/response log when standalone.
interface AgentDebugEntry {
  id: number
  role: 'user' | 'assistant' | 'tool'
  text: string
  thinking: string
  toolCalls: { name: string; args: string }[]
}
const agentDebugEntries = computed<AgentDebugEntry[]>(() => {
  if (!agent) return []
  return agent.messages.value.map((m, i) => ({
    id: i,
    role: m.role,
    text: m.content || '',
    thinking: m.thinking || '',
    toolCalls: (m.tool_calls || []).map(tc => ({ name: tc.function.name, args: tc.function.arguments })),
  }))
})
function prettyArgs(args: string): string {
  try { return JSON.stringify(JSON.parse(args)) } catch { return args }
}

// Refs
const feedbackInput = ref<HTMLTextAreaElement | null>(null)
const voiceBtn = ref<any>(null)

// State
const feedbackText = ref('')
// Programmatic writes (send, history, dictation) resize the composer too.
watch(feedbackText, () => nextTick(autoResizeFeedback))

// Voice input adapters
function getFeedbackText() {
  return feedbackText.value
}
function setFeedbackText(text: string) {
  feedbackText.value = text
}
function focusFeedback() {
  feedbackInput.value?.focus()
}
const conversationHistory = ref<Message[]>([])  // Sent to API for context
// Stable id for the prompt-only conversation: on a plan that keeps conversations,
// the server holds one for it until we say it's over (reset or unmount).
let enhanceSessionId = newSessionId()
let enhanceStarted = false
function endEnhanceConversation() {
  if (!enhanceStarted) return
  enhanceStarted = false
  void axios.post('/api/prompt/agent/end', { session_id: enhanceSessionId }).catch(() => {})
}
const debugHistory = ref<DebugEntry[]>([])  // Debug panel - shows actual requests/responses
let debugEntryId = 0
const lastAIPrompt = ref<string | null>(null)  // Track what AI last returned to detect human edits
const undoStack = ref<string[]>([])
const redoStack = ref<string[]>([])
const isLoading = ref(false)
const error = ref<string | null>(null)
// Discriminator for the last error, e.g. 'llm_insufficient_balance' — drives
// the CTA shown beside the error text; never folded into the error string.
const errorCode = ref<string | null>(null)
const showDebug = ref(false)

const cloudConnecting = ref(false)
async function openCloudUrl(url: string) {
  if (isDesktop()) {
    const { desktop } = await import('../../desktop')
    await desktop.openExternal(url)
  } else {
    window.open(url, '_blank')
  }
}

async function connectStimmaCloud() {
  if (!isAuthenticated.value) {
    window.dispatchEvent(new CustomEvent('open-settings', { detail: 'ai-services' }))
    return
  }
  cloudConnecting.value = true
  try {
    await ensureCloudBaseUrl()
    await openCloudUrl(`${cloudBaseUrl.value}/link/addcredits`)
  } catch (err: any) {
    console.error('Failed to open Stimma account action:', err)
  } finally {
    cloudConnecting.value = false
  }
}

// Queue for sequential enhancement operations
const enhanceQueue = ref<string[]>([])
let isProcessingQueue = false
const feedbackHistory = ref<string[]>([])
const historyIndex = ref(-1)
const tempFeedback = ref('')

const agentTraceCopied = ref(false)
// The mini-agent loop captures its own trace on refused/failed steps.
const agentDebugTrace = computed(() => agent?.lastDebugTrace?.value ?? null)

function stringifyTraceContent(content: any): string {
  if (typeof content === 'string') return content
  if (content == null) return '(none)'
  try { return JSON.stringify(content, null, 2) } catch { return String(content) }
}

// Readable markdown trace — clear section headers so it pastes well into a chat.
function formatDebugTrace(title: string, trace: Record<string, any>): string {
  const lines: string[] = [`# ${title}`, '']
  if (trace.model) lines.push(`- model: ${trace.model}`)
  if (trace.api_base) lines.push(`- api_base: ${trace.api_base}`)
  if (trace.error_type) lines.push(`- error_type: ${trace.error_type}`)
  if (trace.message) lines.push(`- message: ${trace.message}`)
  lines.push('')
  if (Array.isArray(trace.messages)) {
    for (const m of trace.messages) {
      lines.push(`## ${m.role}`, '', stringifyTraceContent(m.content), '')
    }
  } else {
    if (trace.system_prompt) lines.push('## system', '', trace.system_prompt, '')
    if (trace.user_prompt) lines.push('## user', '', trace.user_prompt, '')
  }
  lines.push('## raw_response', '', stringifyTraceContent(trace.raw_response), '')
  return lines.join('\n')
}

async function copyAgentTrace() {
  const trace = agentDebugTrace.value
  if (!trace) return
  if (await copyToClipboard(formatDebugTrace('Tool assistant trace', trace))) {
    agentTraceCopied.value = true
    setTimeout(() => { agentTraceCopied.value = false }, 2000)
  }
}

// Reset conversation history
function resetConversation() {
  endEnhanceConversation()
  enhanceSessionId = newSessionId()
  conversationHistory.value = []
  debugHistory.value = []
  debugEntryId = 0
  lastAIPrompt.value = null
  feedbackText.value = ''
  error.value = null
  errorCode.value = null
}

// Delete a single debug entry
function deleteDebugEntry(id: number) {
  debugHistory.value = debugHistory.value.filter(e => e.id !== id)
}

// Shift+Enter breaks the line (plain Enter sends).
function insertFeedbackNewline() {
  const el = feedbackInput.value
  if (!el) return
  feedbackText.value = insertNewlineAtCaret(el)
  nextTick(autoResizeFeedback)
}

// Grow the composer with its content instead of scrolling a one-line box.
function autoResizeFeedback() {
  const el = feedbackInput.value
  if (!el) return
  el.style.height = 'auto'
  el.style.height = el.scrollHeight + 'px'
}

// Arrows navigate history only while the composer is a single line; once it
// holds a newline they move the caret like a normal textarea.
function onHistoryKey(event: KeyboardEvent, navigate: () => void) {
  if (feedbackText.value.includes('\n')) return
  event.preventDefault()
  navigate()
}

// Navigate feedback history with up/down arrows
function historyUp() {
  if (feedbackHistory.value.length === 0) return
  if (historyIndex.value === -1) {
    tempFeedback.value = feedbackText.value
  }
  if (historyIndex.value < feedbackHistory.value.length - 1) {
    historyIndex.value++
    feedbackText.value = feedbackHistory.value[feedbackHistory.value.length - 1 - historyIndex.value]
  }
}

function historyDown() {
  if (historyIndex.value === -1) return
  historyIndex.value--
  if (historyIndex.value === -1) {
    feedbackText.value = tempFeedback.value
  } else {
    feedbackText.value = feedbackHistory.value[feedbackHistory.value.length - 1 - historyIndex.value]
  }
}

// Undo last change. With the agent injected, drive the shared full-content undo
// (reverts the whole last agent run / pill edit atomically). Prompt-only mode
// uses the local prompt stack written back through the editor handle.
function undo() {
  trackAction('undo')
  if (agent) {
    agent.undo()
    return
  }
  if (undoStack.value.length === 0) return
  const previousPrompt = undoStack.value.pop()!
  redoStack.value.push(props.prompt)
  applyPrompt(previousPrompt)
}

function redo() {
  trackAction('redo')
  if (agent) {
    agent.redo()
    return
  }
  if (redoStack.value.length === 0) return
  const nextPrompt = redoStack.value.pop()!
  undoStack.value.push(props.prompt)
  applyPrompt(nextPrompt)
}

// Button enable/loading state — agent when injected, legacy stacks otherwise.
const canUndo = () => (agent ? agent.canUndo.value : undoStack.value.length > 0)
const canRedo = () => (agent ? agent.canRedo.value : redoStack.value.length > 0)
const feedbackBusy = () => (agent ? agent.running.value : isLoading.value)

// Push current prompt to undo stack before making changes
function pushToUndoStack() {
  undoStack.value.push(props.prompt)
  redoStack.value = []
}

// Feedback box submit. When the mini-agent is provided (ToolView), the feedback
// box drives the tool-calling agent that operates the whole screen. Otherwise
// (prompt-only), fall back to the single-shot /enhance queue.
function enhance() {
  if (llmUnconfigured.value) return
  const text = feedbackText.value.trim()
  if (!text) {
    error.value = 'Enter what you want to change'
    return
  }

  trackAction('send')

  if (agent) {
    error.value = null
    errorCode.value = null
    feedbackHistory.value.push(text)
    feedbackText.value = ''
    historyIndex.value = -1
    tempFeedback.value = ''
    // Agent owns the run (undo snapshot, loop, state). Slash commands handled internally.
    agent.send(text)
    return
  }

  // --- Legacy single-shot path (prompt-only mode) ---
  if (!props.prompt.trim()) {
    error.value = 'Enter a prompt first'
    return
  }

  enhanceQueue.value.push(text)
  feedbackHistory.value.push(text)
  feedbackText.value = ''
  historyIndex.value = -1
  tempFeedback.value = ''
  processEnhanceQueue()
}

// Process queued enhancements one at a time
async function processEnhanceQueue() {
  if (isProcessingQueue) return
  if (enhanceQueue.value.length === 0) return

  isProcessingQueue = true
  isLoading.value = true
  error.value = null
  errorCode.value = null

  while (enhanceQueue.value.length > 0) {
    const feedback = enhanceQueue.value.shift()!
    await doEnhance(feedback)
  }

  isProcessingQueue = false
  isLoading.value = false
  if (allowsAutofocus.value) feedbackInput.value?.focus()
}

// Actually perform the enhancement (prompt-only mode).
async function doEnhance(feedback: string) {
  try {
    const { processed: promptWithPlaceholders, segments } = extractVerbatim(props.prompt)

    const humanEdited = lastAIPrompt.value !== null &&
                        lastAIPrompt.value !== props.prompt &&
                        conversationHistory.value.length > 0

    let previousPromptWithPlaceholders: string | null = null
    if (humanEdited && lastAIPrompt.value) {
      const { processed } = extractVerbatim(lastAIPrompt.value)
      previousPromptWithPlaceholders = processed
    }

    let userMessageContent: string
    if (feedback) {
      if (humanEdited && previousPromptWithPlaceholders) {
        userMessageContent = `The user manually edited the prompt. Here is the before/after:

<previous_prompt>
${previousPromptWithPlaceholders}
</previous_prompt>

<prompt>
${promptWithPlaceholders}
</prompt>

IMPORTANT: The user's edits are INTENTIONAL. If they removed something, do NOT add it back. Work from <prompt>, not <previous_prompt>.

<feedback>${feedback}</feedback>`
      } else {
        userMessageContent = `<prompt>\n${promptWithPlaceholders}\n</prompt>\n\n<feedback>${feedback}</feedback>`
      }
    } else {
      userMessageContent = `Please improve this prompt:\n\n<prompt>\n${promptWithPlaceholders}\n</prompt>`
    }

    debugHistory.value.push({
      id: debugEntryId++,
      type: 'request',
      content: userMessageContent,
      verbatimSegments: segments.length > 0 ? segments : undefined,
      timestamp: new Date()
    })

    let enhancedPrompt: string | null = null
    const MAX_RETRIES = 3

    for (let attempt = 0; attempt < MAX_RETRIES; attempt++) {
      enhanceStarted = true
      const response = await axios.post('/api/prompt/enhance', {
        project_id: props.projectId,
        prompt: promptWithPlaceholders,
        feedback: feedback,
        conversation_history: conversationHistory.value,
        human_edited: humanEdited,
        previous_prompt: previousPromptWithPlaceholders,
        session_id: enhanceSessionId,
      })

      const candidatePrompt = response.data.enhanced_prompt
      const placeholdersPreserved = segments.length === 0 || verifyVerbatimPreserved(candidatePrompt, segments)

      debugHistory.value.push({
        id: debugEntryId++,
        type: 'response',
        content: candidatePrompt,
        status: segments.length > 0
          ? (placeholdersPreserved ? '✓ Placeholders preserved' : `✗ Attempt ${attempt + 1}/${MAX_RETRIES} - placeholders missing`)
          : undefined,
        timestamp: new Date()
      })

      if (segments.length === 0) {
        enhancedPrompt = candidatePrompt
        break
      }
      if (placeholdersPreserved) {
        enhancedPrompt = candidatePrompt
        break
      }
      console.warn(`Attempt ${attempt + 1}: AI removed verbatim placeholders, retrying...`)
    }

    if (enhancedPrompt === null) {
      console.warn('All retries failed to preserve verbatim text, skipping enhancement')
      error.value = 'Enhancement failed to preserve verbatim text'
      return
    }

    const finalPrompt = restoreVerbatim(enhancedPrompt, segments)
    const oldPrompt = props.prompt

    pushToUndoStack()
    lastAIPrompt.value = finalPrompt

    conversationHistory.value.push({ role: 'user', content: userMessageContent })
    conversationHistory.value.push({ role: 'assistant', content: enhancedPrompt })

    applyPrompt(finalPrompt)
    props.editor?.animateDiff(oldPrompt, finalPrompt)

  } catch (err: any) {
    console.error('Failed to enhance prompt', {
      errorType: err?.name || 'Error',
      status: err?.response?.status || null
    })
    const detail = err.response?.data?.detail
    errorCode.value = typeof detail === 'object' ? detail?.code || null : null
    error.value = typeof detail === 'string'
      ? detail
      : detail?.message || 'Failed to enhance prompt'
  }
}

onUnmounted(() => {
  endEnhanceConversation()
  agentFlashTimers.forEach(clearTimeout)
  agentFlashTimers.clear()
})

// The host folds the chat away when it's idle: nothing typed, nothing
// running, settings closed.
defineExpose({
  focus: focusFeedback,
  isIdle: () => !feedbackText.value.trim() && !feedbackBusy() && !showSettings.value,
})
</script>
