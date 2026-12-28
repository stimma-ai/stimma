<template>
  <MediaPickerPopover
    v-if="request"
    :accept="request.accept === 'still' ? 'image' : request.accept"
    :allow-video-frames="request.accept !== 'still'"
    :anchor-el="request.at"
    :show-drop-hint="false"
    :nearby="nearby"
    :multiple="request.accept === 'image' && !request.one"
    :used-ids="used"
    @pick="done([$event])"
    @pick-many="done"
    @browse="fileRef?.click()"
    @close="request = null"
  />
  <input ref="fileRef" type="file" class="hidden" :accept="FILES[request?.accept || 'image']" :multiple="request?.accept === 'image' && !request.one" @change="onFiles" />
</template>

<script setup lang="ts">
// Picks media for the video from the library, or from files, which join the library.
import { computed, inject, ref } from 'vue'
import axios from 'axios'
import MediaPickerPopover from '../components/generation/MediaPickerPopover.vue'
import { useMediaApi } from '../composables/useMediaApi'
import { fetchNearby } from './api'
import { isProductionRevision } from './detect'
import { allItems } from './timeline'
import { useEditor } from './useProductionEditor'
import { CHAT_CLIPS } from './openVideoEditor'
import { addToast, reportActionError } from '../composables/useToasts'

const props = defineProps<{ mediaId: number }>()
const { getMediaItemsBatch } = useMediaApi()
const editor = useEditor()
/** The clips the video plays now. */
const used = computed(() => allItems(editor.state.timeline).flatMap(i => ('media_id' in i ? [i.media_id] : [])))
/** The chat's own clips, and what was made where this video's clips were; the library lists those only once they are kept. */
const chatClips = inject(CHAT_CLIPS, null)
const nearby = {
  label: 'Close at hand',
  load: async () => {
    const [here, ids] = await Promise.all([chatClips?.() ?? [], fetchNearby(props.mediaId).catch(() => [] as number[])])
    const missing = ids.filter(id => !here.some(item => Number(item.id) === id))
    const found = await getMediaItemsBatch(missing)
    // Versions of a video are not clips for it.
    return [...here, ...missing.map(id => found.get(id)).filter(Boolean)].filter(item => !isProductionRevision(item) && Number(item.id) !== props.mediaId)
  },
}

type Accept = 'image' | 'video' | 'audio' | 'still'
const FILES: Record<Accept, string> = { image: 'video/*,image/*', video: 'video/*', audio: 'audio/*,video/*', still: 'image/*' }
const request = ref<{ accept: Accept; at: HTMLElement | null; done: (mediaIds: number[]) => void; one?: boolean } | null>(null)
const fileRef = ref<HTMLInputElement | null>(null)

function done(ids: number[]) {
  const r = request.value
  request.value = null
  r?.done(ids)
}

async function onFiles(event: Event) {
  const input = event.target as HTMLInputElement
  const files = [...(input.files || [])]
  input.value = ''
  const r = request.value
  if (!files.length || !r) return
  request.value = null
  addToast(files.length === 1 ? 'Uploading…' : `Uploading ${files.length} files…`, 'info')
  try {
    const ids: number[] = []
    for (const file of files) {
      const form = new FormData()
      form.append('file', file)
      const kind = file.type.startsWith('video/') ? '-video' : file.type.startsWith('audio/') ? '-audio' : ''
      const { data } = await axios.post(`/api/generate/upload-reference${kind}`, form)
      ids.push(Number(data.media_id))
    }
    r.done(ids)
  } catch (error) { reportActionError("Couldn't upload the file.", error) }
}

/** `image` also takes videos: everything that can be a shot. `still` takes pictures only. */
function open(accept: Accept, at: HTMLElement | null, onPick: (mediaIds: number[]) => void, one = false) {
  request.value = { accept, at, done: onPick, one }
}
defineExpose({ open })
</script>
