<template>
  <!-- Messages sent while the agent works: shown where they will land, faded
       until the agent takes them in, then replaced by the real message. Same
       footprint as a sent bubble (actions row included), so landing never jumps. -->
  <div
    v-for="msg in messages"
    :key="msg.id"
    class="flex justify-end"
    data-pending-message
    :data-pending-id="msg.id"
  >
    <div class="max-w-[50%] min-w-0">
      <div class="bg-surface-raised text-content rounded-lg px-4 py-2.5 compact:text-read opacity-60 outline-dashed outline-1 -outline-offset-1 outline-edge">
        <div v-if="msg.attachments && msg.attachments.length > 0" class="flex gap-2 mb-2">
          <div
            v-for="(attachment, i) in msg.attachments"
            :key="i"
            class="w-16 h-16 rounded overflow-hidden flex-shrink-0 bg-matte"
          >
            <span v-if="attachment.workspace_ref" class="text-xs font-mono p-2 break-all">{{ attachment.filename }}</span>
            <MediaImage
              v-else-if="attachment.media_id"
              :media-id="attachment.media_id"
              :thumbnail="true"
              :thumbnail-size="128"
              container-class="w-full h-full"
            />
            <AppImage v-else :src="attachmentUrl(attachment)" container-class="w-full h-full" />
          </div>
        </div>
        <div v-if="parsed(msg).refs.length > 0" class="flex flex-wrap gap-1 mb-2">
          <FlowRefChip
            v-for="r in parsed(msg).refs"
            :key="r.refKey"
            :label="r.label"
            :breadcrumb="r.breadcrumb"
            variant="bubble"
          />
        </div>
        <span v-if="bodyText(msg)" class="whitespace-pre-wrap break-words select-text" data-pending-text>{{ bodyText(msg) }}</span>
      </div>
      <div class="flex items-center justify-end gap-1 mt-1 min-h-[22px]">
        <button
          v-if="isEditableQueuedMessage(msg)"
          type="button"
          data-pending-retract
          class="p-1 rounded-md text-content-muted hover:text-content hover:bg-overlay-subtle transition-colors focus-visible:outline-none focus-visible:ring-2 ring-accent/60 ring-offset-1 ring-offset-surface"
          :title="msg.held ? 'Back to the composer' : 'Take back'"
          :aria-label="msg.held ? 'Back to the composer' : 'Take back'"
          @click="emit('retract', msg.id)"
        >
          <XMarkIcon class="w-3.5 h-3.5" />
        </button>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { XMarkIcon } from '@heroicons/vue/24/outline'
import { MediaImage, AppImage } from '../media'
import FlowRefChip from '../flow/FlowRefChip.vue'
import { getApiBase } from '../../apiConfig'
import { getCurrentProfileId } from '../../composables/useProfile'
import { getCachedPin } from '../../composables/usePinLock'
import { parseMessageReferences } from '../../composables/useFlowReferences'
import { isEditableQueuedMessage, type QueuedMessage } from '../../composables/useChatLiveState'

defineProps<{
  messages: QueuedMessage[]
}>()

const emit = defineEmits<{
  retract: [id: string]
}>()

// Pending text carries baked-in reference headers; show what the user typed.
function parsed(msg: QueuedMessage) {
  return parseMessageReferences(msg.text || '')
}

function bodyText(msg: QueuedMessage): string {
  const { refs, text } = parsed(msg)
  if (text || refs.length > 0 || msg.attachments?.length) return text
  const count = msg.selected_media_ids?.length ?? 0
  return count > 0 ? `${count} selected ${count === 1 ? 'item' : 'items'}` : ''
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
