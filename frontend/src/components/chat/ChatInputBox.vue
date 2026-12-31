<template>
  <div
    class="relative"
    @dragover.prevent="onDragOver"
    @dragenter.prevent="onDragOver"
    @dragleave="onDragLeave"
    @drop.prevent="onDrop"
  >
    <div v-if="modelChoices.length" class="absolute bottom-full left-0 z-menu mb-1.5 w-full max-w-[400px] rounded-lg border border-edge bg-surface shadow-xl">
      <div class="px-3 pb-1 pt-2 text-xs text-content-muted">Delegate to a model</div>
      <div :id="mentionId" role="listbox" aria-label="Agent models" class="max-h-[28vh] overflow-y-auto p-1 custom-scrollbar">
        <button
          v-for="(model, index) in modelChoices" :id="`${mentionId}-${index}`" :key="model.slug"
          type="button" role="option" :aria-selected="index === mentionIndex" tabindex="-1"
          class="flex w-full min-h-9 items-center gap-2 rounded-md px-2 text-left text-sm coarse:min-h-11"
          :class="index === mentionIndex ? 'bg-overlay-strong' : 'hover:bg-overlay-subtle'"
          :title="model.slug" @mousedown.prevent @click="chooseModel(model)"
        >
          <span class="min-w-0 flex-1 truncate text-content">{{ model.name }}</span>
          <span class="max-w-[42%] truncate text-xs text-content-muted">{{ model.provider_name || model.slug }}</span>
        </button>
      </div>
    </div>
    <!-- Drop overlay -->
    <Transition name="fade">
      <div
        v-if="dragging && !agentUnavailable"
        class="pointer-events-none absolute inset-0 bg-accent/10 backdrop-blur-sm z-10 flex items-center justify-center rounded-lg border-2 border-dashed border-accent/50"
      >
        <div class="flex flex-col items-center gap-2 text-accent">
          <svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor" class="w-10 h-10">
            <path stroke-linecap="round" stroke-linejoin="round" d="M3 16.5v2.25A2.25 2.25 0 0 0 5.25 21h13.5A2.25 2.25 0 0 0 21 18.75V16.5m-13.5-9L12 3m0 0 4.5 4.5M12 3v13.5" />
          </svg>
          <span class="text-sm font-medium">Drop asset here</span>
        </div>
      </div>
    </Transition>

    <!-- Composer shell. Fill-only (DESIGN.md 1.4): one background step, no
         hairline. Three explicit looks: resting (fill alone, the same on every
         layout), focused (a quiet accent ring, only while the person has really
         focused it) and contextual (attached under a tray, squared on top).
         Focus the page gives it on load stays quiet until the person types or
         clicks, as in ListSearch. Meta line, placeholder and model picker all
         start at one left edge (16px). -->
    <div
      class="bg-field overflow-hidden transition-shadow duration-150"
      :class="[
        attachedTop ? 'rounded-b-lg border-t border-edge-subtle' : 'rounded-lg',
        ringVisible ? 'ring-1 ring-accent/40' : '',
      ]"
      data-composer-shell
      :data-composer-state="attachedTop ? 'contextual' : ringVisible ? 'focused' : 'resting'"
      @focusin="hasFocus = true"
      @focusout="onShellFocusOut"
      @pointerdown="quiet = false"
      @keydown="quiet = false"
    >
      <!-- Optional header above attachments — used by FlowView to render
           the context-reference tray. The unavailable state replaces the
           whole typing region, including empty context. -->
      <slot v-if="!agentUnavailable" name="context-header" />

      <div v-if="context && !agentUnavailable" class="mx-4 truncate pt-3 text-[11px] leading-4 text-content-muted" data-composer-context>{{ context }}</div>

      <!-- Attachments preview -->
      <ChatInputAttachments
        v-if="!agentUnavailable && (attachments.length > 0 || uploadingCount > 0)"
        :attachments="attachments"
        :uploading="uploadingCount"
        @remove="removeAttachment"
      />

      <AgentUnavailableInput v-if="agentUnavailable" />

      <!-- The textarea owns scrolling so the browser can keep its caret visible. -->
      <div v-else class="mx-4 coarse:mt-0"
        :class="context ? 'mt-1.5' : 'mt-3'">
        <textarea v-no-autocorrect
          ref="textareaRef"
          :value="inputText"
          :aria-controls="modelChoices.length ? mentionId : undefined"
          :aria-activedescendant="modelChoices.length ? `${mentionId}-${mentionIndex}` : undefined"
          :aria-autocomplete="agentMentions ? 'list' : undefined"
          @input="setText($event.target.value); updateMention()"
          @click="updateMention"
          @blur="closeMention"
          :placeholder="placeholder"
          :rows="rows"
          class="chat-input-textarea w-full bg-transparent text-content p-0 coarse:py-2.5 focus:outline-none resize-none block overflow-y-auto"
          @keydown="onTextareaKeydown"
          @keyup="onTextareaKeyup"
        />
      </div>

      <!-- Action bar: two groups, the model on the left and the utilities with
           send on the right. The utilities (attach, skills, voice) are one
           cluster; send stands apart from it. In a narrow chat the model
           shows as its icon alone, so the two groups never overlap. -->
      <div
        class="@container/inputbar flex items-center justify-between gap-3 px-2 pb-2 pt-2 coarse:pb-1.5 coarse:pt-1"
        :class="agentUnavailable ? 'border-t border-edge-subtle' : ''"
      >
        <!-- Left: model picker -->
        <div class="flex min-w-0 items-center">
          <div v-if="agentUnavailable" class="pointer-events-none opacity-50">
            <slot name="model-picker" />
          </div>
          <slot v-else name="model-picker" />
        </div>

        <div class="flex flex-none items-center gap-3">
          <!-- Utilities: attach, extra toolbar controls (the skills menu), voice -->
          <div class="flex items-center gap-0.5">
            <button
              :disabled="agentUnavailable"
              @click="openUploadPicker"
              class="w-8 h-8 coarse:w-11 coarse:h-11 flex items-center justify-center rounded-md text-content-muted hover:text-content-secondary hover:bg-overlay-subtle transition-colors disabled:pointer-events-none disabled:opacity-50"
              title="Add image or font"
            >
              <svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor" class="w-icon-nav h-icon-nav">
                <path stroke-linecap="round" stroke-linejoin="round" d="M12 4.5v15m7.5-7.5h-15" />
              </svg>
            </button>
            <slot v-if="!agentUnavailable" name="toolbar-extra" />
            <button
              v-if="agentUnavailable"
              type="button"
              disabled
              class="flex h-8 w-8 items-center justify-center rounded-md text-content-muted opacity-50"
              title="Voice input unavailable"
            >
              <svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor" class="h-icon-nav w-icon-nav">
                <rect x="9" y="3" width="6" height="12" rx="3" />
                <path stroke-linecap="round" d="M5.5 11.5a6.5 6.5 0 0 0 13 0M12 18v3M9 21h6" />
              </svg>
            </button>
            <VoiceInputButton v-else ref="voiceBtn" :get-text="getText" :set-text="setText" :focus="focusTextarea" :surface="voiceSurface" />
          </div>

          <!-- Right: slot for custom buttons, or default send -->
          <SendButton v-if="agentUnavailable" disabled title="Send unavailable" />
          <slot v-else name="actions" :text="inputText" :uploading="uploadingCount > 0">
            <SendButton
              :title="uploadingCount > 0 ? 'Uploading…' : 'Send'"
              :disabled="(!inputText.trim() && attachments.length === 0) || uploadingCount > 0 || disabled"
              @click="$emit('submit')"
            />
          </slot>
        </div>
      </div>
    </div>

    <!-- Hidden file input -->
    <input
      ref="uploadInputRef"
      type="file"
      accept="image/jpeg,image/png,image/webp,video/*,audio/*,.ttf,.otf"
      multiple
      class="hidden"
      :disabled="agentUnavailable"
      @change="handleUploadSelect"
    />
  </div>
</template>

<script setup>
import { addToast, reportActionError } from '../../composables/useToasts'
import { ref, computed, nextTick, onMounted, onUnmounted, watch } from 'vue'
import axios from 'axios'
import { isChatFont, uploadChatFont } from '../../utils/chatFonts'
import ChatInputAttachments from './ChatInputAttachments.vue'
import VoiceInputButton from '../voice/VoiceInputButton.vue'
import AgentUnavailableInput from './AgentUnavailableInput.vue'
import SendButton from '../ui/SendButton.vue'
import { useOwnerProject } from '../../composables/useProjectScope'
import { appendProjectId } from '../../utils/projectScope'
import { limitUpload } from '../../utils/uploadLimit'
import { useAgentMentions } from '../../composables/useAgentMentions'
import { useViewport } from '../../composables/useViewport'
import { settleDroppedMedia } from '../../stores/dragStore'
import { onEditorSaved } from '../../imageEditor/stack/editorSaves'

const props = defineProps({
  modelValue: { type: String, default: '' },
  // Optional shared draft: only the composer reads its text during rendering.
  // The host can read/write it in event handlers without rendering history on
  // every keystroke. Existing v-model consumers retain their usual behavior.
  chatId: Number,
  draft: { type: Object, default: null },
  placeholder: { type: String, default: 'Type a message...' },
  // Something (the message queue) is docked on top; square the top corners.
  attachedTop: { type: Boolean, default: false },
  rows: { type: Number, default: 1 },
  disabled: { type: Boolean, default: false },
  agentUnavailable: { type: Boolean, default: false },
  agentMentions: { type: Boolean, default: false },
  attachments: { type: Array, default: () => [] },
  // Telemetry surface for voice input: main_chat | flow_chat
  voiceSurface: { type: String, default: 'main_chat' },
  // The chat's project. Uploaded attachments become assets in it. When the
  // host doesn't pass one, the active working project is used.
  projectId: { type: Number, default: undefined },
  // The one optional context line (where the message lands). Quiet, on the
  // composer's own left edge; a host never builds its own.
  context: { type: String, default: '' }
})

const emit = defineEmits([
  'update:modelValue',
  'submit',
  'keydown',
  'attach-workspace-file',
  'update:attachments'
])

const { keyboardOpen } = useViewport()
const textareaRef = ref(null)
// Keep the exposed scrolling element available to existing hosts.
const scrollWrapRef = textareaRef
const uploadInputRef = ref(null)
const dragging = ref(false)
const voiceBtn = ref(null)
const inputText = computed(() => props.draft ? props.draft.text : props.modelValue)
const uploadProjectId = useOwnerProject(() => props.projectId)
let resizeFrame = null

const { listId: mentionId, choices: modelChoices, index: mentionIndex, close: closeMention,
  update: updateMention, choose: chooseModel, keydown: mentionKeydown } = useAgentMentions(
  textareaRef, () => props.agentMentions && !props.agentUnavailable, setText)
watch(() => props.chatId, closeMention)
watch(inputText, text => { if (!text) closeMention() })

// Space-to-dictate (when empty) + propagate keydown for history nav etc.
function onTextareaKeydown(event) {
  if (event.isComposing || mentionKeydown(event)) return
  if (event.key === 'Enter' && !event.shiftKey && !event.ctrlKey && !event.altKey && !event.metaKey) {
    event.preventDefault()
    if (uploadingCount.value === 0) emit('submit')
  }
  if (['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) closeMention()
  voiceBtn.value?.handleInputKeydown(event)
  emit('keydown', event)
}

function onTextareaKeyup(event) {
  voiceBtn.value?.handleInputKeyup(event)
}

// Focus ring: shown on real focus only. `focusQuietly()` is for focus a page
// gives the field on load; no ring until the person interacts.
const hasFocus = ref(false)
const quiet = ref(false)
const ringVisible = computed(() => hasFocus.value && !quiet.value)
function onShellFocusOut(event) {
  if (event.currentTarget.contains(event.relatedTarget)) return
  hasFocus.value = false
  quiet.value = false
}
function focusQuietly() {
  quiet.value = true
  textareaRef.value?.focus()
}

// Expose refs so parent can access textarea
defineExpose({
  textareaRef,
  scrollWrapRef,
  focus: () => textareaRef.value?.focus(),
  focusQuietly,
  autoResize,
  // Photos still uploading: a message sent now would go without them.
  uploading: computed(() => uploadingCount.value > 0),
  addAttachmentFromMediaId
})

// ==================== Voice input ====================

function getText() {
  return inputText.value || ''
}

function setText(text) {
  if (props.draft) props.draft.text = text
  else emit('update:modelValue', text)
  autoResize()
}

function focusTextarea() {
  textareaRef.value?.focus()
}

function autoResize() {
  if (resizeFrame !== null) return
  resizeFrame = requestAnimationFrame(() => {
    resizeFrame = null
    resizeTextarea()
  })
}

function resizeTextarea() {
  const el = textareaRef.value
  if (!el) return
  // Measuring at auto height temporarily collapses the field and can reset its
  // scroll offset. Preserve the browser's caret scroll (or the user's scroll).
  const scrollTop = el.scrollTop
  el.style.height = 'auto'
  const lineHeight = parseFloat(getComputedStyle(el).lineHeight || '24')
  const minHeight = el.rows * lineHeight
  // With the phone's keyboard up, a long message takes at most about a quarter
  // of what is left and scrolls, so the conversation above it stays in view.
  const maxHeight = keyboardOpen.value
    ? Math.min(10 * lineHeight, Math.max(2 * lineHeight, window.innerHeight * 0.28))
    : 10 * lineHeight
  el.style.height = Math.min(maxHeight, Math.max(minHeight, el.scrollHeight)) + 'px'
  el.scrollTop = scrollTop
}

// ==================== Attachments ====================

// Several uploads can finish before the host re-renders with the list this
// composer last emitted. Build on that list, not the possibly stale prop, so
// no finished upload overwrites another.
let emittedAttachments = null
watch(() => props.attachments, () => { emittedAttachments = null })
function currentAttachments() {
  return emittedAttachments ?? props.attachments
}

function updateAttachments(newAttachments) {
  emittedAttachments = newAttachments
  emit('update:attachments', newAttachments)
}

function removeAttachment(index) {
  const updated = [...currentAttachments()]
  updated.splice(index, 1)
  updateAttachments(updated)
}

function addAttachmentFromMediaId(mediaId) {
  if (props.agentUnavailable) return
  if (currentAttachments().some(a => a.media_id === mediaId)) return
  updateAttachments([...currentAttachments(), { media_id: mediaId }])
}

// An image attached while its edits were still open in the editor: a later save
// replaces that picture, so the attachment moves on to the one that did.
onUnmounted(onEditorSaved(({ previousMediaId, mediaId, replaced }) => {
  if (!replaced || !currentAttachments().some(a => a.media_id === previousMediaId)) return
  const others = currentAttachments().filter(a => a.media_id !== mediaId)
  updateAttachments(others.map(a => a.media_id === previousMediaId ? { media_id: mediaId } : a))
}))

function openUploadPicker() {
  if (props.agentUnavailable) return
  uploadInputRef.value?.click()
}

async function handleUploadSelect(event) {
  const files = Array.from(event.target.files || [])
  event.target.value = ''
  await uploadFilesToAttachments(files)
}

// Photos still uploading. A chat's draft carries the count, so every
// composer showing that chat (full size or docked) holds Send until they land.
const localUploading = ref(0)
const uploadingCount = computed(() => props.draft ? (props.draft.uploading || 0) : localUploading.value)
function addUploading(draft, delta) {
  if (draft) draft.uploading = Math.max(0, (draft.uploading || 0) + delta)
  else localUploading.value += delta
}

async function uploadFilesToAttachments(files) {
  if (!files.length) return
  const accepted = files.filter(file => uploadKind(file) || isChatFont(file))
  if (accepted.length < files.length) addToast('Attach pictures, videos, sounds or fonts.', 'error')
  if (!accepted.length) return
  // Where the files land is fixed when they are picked, even if the person
  // moves on to another chat or project before they finish.
  const draft = props.draft
  const chatId = props.chatId
  const projectId = uploadProjectId.value
  let failed = 0
  addUploading(draft, accepted.length)
  const results = await Promise.all(accepted.map(file => limitUpload(() => uploadOne(file, projectId, chatId))
    .catch(error => {
      if (++failed === 1) reportActionError(accepted.length > 1 ? "Couldn't upload some files." : "Couldn't upload file.", error)
      return null
    })
    .finally(() => addUploading(draft, -1))))
  const added = results.filter(Boolean)
  if (!added.length) return
  // An upload may finish after navigation. Attach to its original draft, in pick order.
  if (draft) draft.attachments.push(...added)
  else updateAttachments([...currentAttachments(), ...added])
}

/** Picture, video or sound; by name when the system gives the file no type. */
function uploadKind(file) {
  const kind = file.type.split('/')[0]
  if (['image', 'video', 'audio'].includes(kind)) return kind
  if (file.type) return null
  return /\.(mp4|mov|m4v|webm|mkv)$/i.test(file.name) ? 'video' : /\.(mp3|wav|m4a|aac|flac|ogg|opus)$/i.test(file.name) ? 'audio' : null
}

async function uploadOne(file, projectId, chatId) {
  if (isChatFont(file)) {
    // Home creates the chat on Send. Keep the File in memory until then.
    if (!chatId) return { filename: file.name, workspace_ref: {}, pendingFont: file }
    return uploadChatFont(chatId, file)
  }
  const formData = new FormData()
  formData.append('file', file)
  appendProjectId(formData, projectId)
  const kind = uploadKind(file)
  const response = await axios.post(`/api/generate/upload-reference${kind === 'image' ? '' : `-${kind}`}`, formData, {
    headers: { 'Content-Type': 'multipart/form-data' }
  })
  return {
    media_id: response.data.media_id,
    path: response.data.path,
    filename: response.data.filename
  }
}

// ==================== Drag-drop ====================

function onDragOver() {
  if (props.agentUnavailable) return
  dragging.value = true
}

function resetDragging() {
  dragging.value = false
}

function onDragLeave(event) {
  // Ignore transitions between descendants of the input. Without this check,
  // moving over attachments and controls can briefly dismiss the overlay.
  const nextTarget = event.relatedTarget
  if (nextTarget instanceof Node && event.currentTarget.contains(nextTarget)) return
  resetDragging()
}

async function onDrop(event) {
  resetDragging()
  if (props.agentUnavailable) return

  const workspaceFile = event.dataTransfer?.getData('application/x-stimma-workspace-file')
  if (workspaceFile) {
    try { emit('attach-workspace-file', JSON.parse(workspaceFile)) } catch { /* Ignore malformed external drags. */ }
    nextTick(() => textareaRef.value?.focus())
    return
  }

  // A drag of several picked images from a chat collection.
  try {
    const items = JSON.parse(event.dataTransfer?.getData('application/x-stimma-assets') || '{}').items || []
    if (items.length > 1 && items.every(item => item.media_id)) {
      updateAttachments([...currentAttachments(), ...items.filter(item => !currentAttachments().some(a => a.media_id === item.media_id)).map(item => ({ media_id: item.media_id }))])
      nextTick(() => textareaRef.value?.focus())
      return
    }
  } catch { /* Ignore malformed external drags. */ }

  // Check for media_id from in-app drag
  const mediaId = event.dataTransfer?.getData('application/x-media-id')
  if (mediaId) {
    const [settled] = await settleDroppedMedia([parseInt(mediaId)])
    if (settled) addAttachmentFromMediaId(settled)
    nextTick(() => textareaRef.value?.focus())
    return
  }

  // Check for files (external drag)
  const files = event.dataTransfer?.files
  if (files && files.length > 0) {
    await uploadFilesToAttachments(Array.from(files))
    nextTick(() => textareaRef.value?.focus())
  }
}

onMounted(() => {
  autoResize()
  // A drag can start inside this composer and be dropped elsewhere. In that
  // case the composer receives neither drop nor a reliable dragleave, while
  // dragend still reaches the window.
  window.addEventListener('dragend', resetDragging, true)
  window.addEventListener('drop', resetDragging, true)
})

onUnmounted(() => {
  if (resizeFrame !== null) cancelAnimationFrame(resizeFrame)
  window.removeEventListener('dragend', resetDragging, true)
  window.removeEventListener('drop', resetDragging, true)
})

watch(() => props.agentUnavailable, unavailable => {
  if (unavailable) resetDragging()
})

// Includes programmatic changes (history navigation, send/restore, dictation).
watch([inputText, keyboardOpen], autoResize, { flush: 'post' })
</script>
