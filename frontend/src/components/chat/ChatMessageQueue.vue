<template>
  <!-- Docks on top of the composer; ChatView's dock rounds and divides the stack. -->
  <div class="bg-field divide-y divide-edge-subtle" data-chat-queue>
    <div
      v-for="msg in messages"
      :key="msg.id"
      :draggable="canReorder(msg) && editingId !== msg.id"
      data-queue-item
      :data-queue-id="msg.id"
      :data-queue-mode="msg.mode"
      :data-queue-editable="isEditable(msg) ? 'true' : 'false'"
      class="flex items-center gap-2 min-h-10 py-1.5 pl-2.5 pr-1.5 transition-colors"
      :class="[
        draggingId === msg.id ? 'opacity-50' : '',
        dragOverId === msg.id && draggingId && draggingId !== msg.id ? 'border-t-2 border-t-accent bg-overlay-subtle/60' : '',
      ]"
      @dragstart="onDragStart($event, msg)"
      @dragover="onDragOver($event, msg)"
      @dragleave="onDragLeave(msg)"
      @drop="onDrop($event, msg)"
      @dragend="onDragEnd"
    >
      <!-- Drag handle for stacked editable follow-ups -->
      <span
        v-if="canReorder(msg) && editingId !== msg.id"
        class="flex items-center justify-center w-4 h-6 text-content-muted hover:text-content-secondary cursor-grab active:cursor-grabbing flex-shrink-0"
        title="Drag to reorder"
        data-queue-drag-handle
      >
        <Bars2Icon class="w-3.5 h-3.5" />
      </span>

      <div v-if="msg.attachments && msg.attachments.length > 0" class="flex gap-0.5 flex-shrink-0">
        <div
          v-for="(attachment, i) in msg.attachments.slice(0, 3)"
          :key="i"
          class="w-7 h-7 rounded-media overflow-hidden bg-matte"
        >
          <span
            v-if="attachment.workspace_ref"
            class="w-full h-full flex items-center justify-center text-[9px] font-mono text-content-muted truncate px-0.5"
            :title="attachment.filename"
          >{{ attachment.filename }}</span>
          <MediaImage
            v-else-if="attachment.media_id"
            :media-id="attachment.media_id"
            :thumbnail="true"
            :thumbnail-size="64"
            container-class="w-full h-full"
          />
          <AppImage v-else :src="attachmentUrl(attachment)" container-class="w-full h-full" />
        </div>
      </div>

      <!-- Inline edit mode -->
      <div v-if="editingId === msg.id" class="flex-1 min-w-0 flex items-start gap-1.5">
        <textarea
          ref="editInputRef"
          v-model="editDraft"
          rows="1"
          data-queue-edit-input
          class="flex-1 min-w-0 min-h-7 max-h-28 px-2 py-1 rounded-md bg-overlay-subtle border border-edge text-sm leading-snug text-content resize-none overflow-y-auto focus:outline-none focus:border-accent"
          @input="resizeEditInput"
          @keydown.enter.exact.prevent="commitEdit(msg)"
          @keydown.esc.prevent="cancelEdit"
        />
        <button
          type="button"
          data-queue-edit-save
          class="h-[26px] px-2.5 rounded-md bg-accent text-accent-on text-xs font-medium hover:bg-accent/90 transition-colors disabled:opacity-50"
          :disabled="!canCommitEdit(msg)"
          @click="commitEdit(msg)"
        >
          Save
        </button>
        <button
          type="button"
          data-queue-edit-cancel
          class="h-[26px] px-2 rounded-md text-xs text-content-muted hover:text-content hover:bg-overlay-subtle transition-colors"
          @click="cancelEdit"
        >
          Cancel
        </button>
      </div>

      <!-- Display mode -->
      <template v-else>
        <div class="flex-1 min-w-0 flex items-baseline gap-2">
          <span
            class="flex-1 min-w-0 text-sm line-clamp-2 break-words"
            :class="msg.mode === 'steer' ? 'text-content' : 'text-content-secondary'"
            data-queue-text
          >
            {{ previewText(msg) }}
          </span>
          <span
            v-if="msg.held && isEditable(msg)"
            class="flex-shrink-0 text-[11px] text-content-muted"
            title="Paused after Stop — click Send to run"
          >
            Paused
          </span>
        </div>

        <div class="flex items-center gap-0.5 flex-shrink-0">
          <!-- Reorder up/down buttons for stacked editable items -->
          <template v-if="canReorder(msg)">
            <IconButton
              title="Move up"
              data-queue-move-up
              :disabled="editableIndex(msg) <= 0"
              @click="moveEditable(msg.id, -1)"
            >
              <ChevronUpIcon class="w-3.5 h-3.5" />
            </IconButton>
            <IconButton
              title="Move down"
              data-queue-move-down
              :disabled="editableIndex(msg) >= editableIds.length - 1"
              @click="moveEditable(msg.id, 1)"
            >
              <ChevronDownIcon class="w-3.5 h-3.5" />
            </IconButton>
          </template>

          <span
            v-if="msg.mode === 'steer' || !isEditable(msg)"
            class="h-[26px] px-2.5 inline-flex items-center gap-1.5 rounded-md border border-accent/30 text-xs text-accent"
          >
            <Spinner size="sm" />Steering
          </span>
          <template v-else>
            <button
              type="button"
              data-queue-steer
              class="h-[26px] px-2.5 rounded-md border border-edge bg-surface-raised/50 text-xs text-content-secondary hover:bg-surface-raised hover:text-content transition-colors"
              :title="agentBusy ? 'Send into the current turn after the running step' : 'Send now'"
              @click="emit('steer', msg.id)"
            >
              {{ agentBusy ? 'Steer' : 'Send' }}
            </button>
            <button
              v-if="agentBusy"
              type="button"
              data-queue-restart
              :disabled="restarting"
              class="h-[26px] px-2 rounded-md border border-edge bg-surface-raised/50 text-xs text-content-secondary hover:bg-surface-raised hover:text-content transition-colors disabled:opacity-50"
              title="Stop the current turn and start immediately with this message"
              @click="emit('restart', msg.id)"
            >
              Restart
            </button>
            <IconButton title="Edit" data-queue-edit @click="startEdit(msg)">
              <PencilIcon class="w-4 h-4" />
            </IconButton>
            <IconButton title="Delete" data-queue-remove @click="emit('remove', msg.id)">
              <TrashIcon class="w-4 h-4" />
            </IconButton>
          </template>
        </div>
      </template>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import {
  Bars2Icon,
  ChevronDownIcon,
  ChevronUpIcon,
  PencilIcon,
  TrashIcon,
} from '@heroicons/vue/24/outline'
import IconButton from '../ui/IconButton.vue'
import Spinner from '../ui/Spinner.vue'
import { MediaImage, AppImage } from '../media'
import { getApiBase } from '../../apiConfig'
import { getCurrentProfileId } from '../../composables/useProfile'
import { getCachedPin } from '../../composables/usePinLock'
import { formatReferencesForMessage, parseMessageReferences } from '../../composables/useFlowReferences'
import { isEditableQueuedMessage, type QueuedMessage } from '../../composables/useChatLiveState'

export type { QueuedMessage }

const props = withDefaults(defineProps<{
  messages: QueuedMessage[]
  agentBusy?: boolean
  restarting?: boolean
}>(), {
  agentBusy: false,
  restarting: false,
})

const emit = defineEmits<{
  steer: [id: string]
  restart: [id: string]
  'save-edit': [payload: { id: string; text: string }]
  remove: [id: string]
  reorder: [ids: string[]]
}>()

const editingId = ref<string | null>(null)
const editDraft = ref('')
const editInputRef = ref<HTMLTextAreaElement[] | HTMLTextAreaElement | null>(null)
const draggingId = ref<string | null>(null)
const dragOverId = ref<string | null>(null)

const editableIds = computed(() => props.messages.filter(isEditableQueuedMessage).map(m => m.id))

function isEditable(msg: QueuedMessage): boolean {
  return isEditableQueuedMessage(msg)
}

function canReorder(msg: QueuedMessage): boolean {
  return isEditable(msg) && editableIds.value.length > 1
}

function editableIndex(msg: QueuedMessage): number {
  return editableIds.value.indexOf(msg.id)
}

function resizeEditInput() {
  const el = Array.isArray(editInputRef.value) ? editInputRef.value[0] : editInputRef.value
  if (!el) return
  el.style.height = 'auto'
  el.style.height = `${Math.min(el.scrollHeight, 112)}px`
}

// Cancel inline editing if the item was picked up or removed underneath us.
watch(() => props.messages, (list) => {
  if (!editingId.value) return
  const active = list.find(m => m.id === editingId.value)
  if (!active || !isEditable(active)) {
    editingId.value = null
    editDraft.value = ''
  }
})

function startEdit(msg: QueuedMessage) {
  if (!isEditable(msg)) return
  const parsed = parseMessageReferences(msg.text || '')
  editingId.value = msg.id
  editDraft.value = parsed.text
  nextTick(() => {
    const el = Array.isArray(editInputRef.value) ? editInputRef.value[0] : editInputRef.value
    if (el) {
      resizeEditInput()
      el.focus()
      el.select()
    }
  })
}

function cancelEdit() {
  editingId.value = null
  editDraft.value = ''
}

function canCommitEdit(msg: QueuedMessage): boolean {
  const trimmed = editDraft.value.trim()
  if (trimmed.length > 0) return true
  const { refs } = parseMessageReferences(msg.text || '')
  if (refs.length > 0) return true
  if (msg.attachments && msg.attachments.length > 0) return true
  if (msg.selected_media_ids && msg.selected_media_ids.length > 0) return true
  return false
}

function commitEdit(msg: QueuedMessage) {
  if (!canCommitEdit(msg)) return
  const { refs } = parseMessageReferences(msg.text || '')
  const trimmed = editDraft.value.trim()
  const header = refs.length > 0 ? formatReferencesForMessage(refs) : ''
  const nextText = header ? (trimmed ? `${header}\n\n${trimmed}` : header) : trimmed
  editingId.value = null
  editDraft.value = ''
  if (nextText !== (msg.text || '')) {
    emit('save-edit', { id: msg.id, text: nextText })
  }
}

function moveEditable(id: string, delta: -1 | 1) {
  const ids = [...editableIds.value]
  const index = ids.indexOf(id)
  const target = index + delta
  if (index === -1 || target < 0 || target >= ids.length) return
  const [moved] = ids.splice(index, 1)
  ids.splice(target, 0, moved)
  emit('reorder', ids)
}

function onDragStart(event: DragEvent, msg: QueuedMessage) {
  if (!canReorder(msg) || editingId.value === msg.id) return
  draggingId.value = msg.id
  if (event.dataTransfer) {
    event.dataTransfer.effectAllowed = 'move'
    event.dataTransfer.setData('text/plain', msg.id)
  }
}

function onDragOver(event: DragEvent, msg: QueuedMessage) {
  if (!draggingId.value || !canReorder(msg) || draggingId.value === msg.id) return
  event.preventDefault()
  if (event.dataTransfer) event.dataTransfer.dropEffect = 'move'
  dragOverId.value = msg.id
}

function onDragLeave(msg: QueuedMessage) {
  if (dragOverId.value === msg.id) dragOverId.value = null
}

function onDrop(event: DragEvent, target: QueuedMessage) {
  if (!draggingId.value || !canReorder(target)) return
  event.preventDefault()
  const sourceId = draggingId.value
  draggingId.value = null
  dragOverId.value = null
  if (sourceId === target.id) return
  const ids = [...editableIds.value]
  const fromIdx = ids.indexOf(sourceId)
  const toIdx = ids.indexOf(target.id)
  if (fromIdx === -1 || toIdx === -1) return
  const [moved] = ids.splice(fromIdx, 1)
  ids.splice(toIdx, 0, moved)
  emit('reorder', ids)
}

function onDragEnd() {
  draggingId.value = null
  dragOverId.value = null
}

// Queued text carries baked-in reference headers; show what the user typed.
function previewText(msg: QueuedMessage): string {
  const { refs, text } = parseMessageReferences(msg.text || '')
  if (text) return text
  if (refs.length > 0) return refs.map(r => r.label).join(', ')
  if (msg.attachments && msg.attachments.length > 0) return ''
  if (msg.selected_media_ids && msg.selected_media_ids.length > 0) {
    const count = msg.selected_media_ids.length
    return `${count} selected ${count === 1 ? 'item' : 'items'}`
  }
  return msg.text || ''
}

function attachmentUrl(attachment: any): string {
  if (!attachment.path) return ''
  const profileId = getCurrentProfileId()
  const pin = getCachedPin(profileId)
  let url = `${getApiBase()}/generate/reference-file?path=${encodeURIComponent(attachment.path)}&profile=${encodeURIComponent(profileId)}`
  if (pin) url += `&pin=${encodeURIComponent(pin)}`
  return url
}
</script>
