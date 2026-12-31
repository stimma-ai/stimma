<template>
  <div class="h-full min-h-0 bg-base">
    <ImageEditorView
      v-if="open"
      :asset-id="assetId"
      :revision-id="revisionId"
      @current="revisionId = undefined"
      @edit-newest="restart(undefined)"
    />
  </div>
</template>

<script setup lang="ts">
/**
 * An Asset's editor tab: which version it is editing, and starting over when
 * that changes. The editor itself edits one stack from mount to unmount.
 */
import { nextTick, onActivated, onDeactivated, ref, watch } from 'vue'
import ImageEditorView from './ImageEditorView.vue'
import { editorRequests, takeEditorRequest } from '../imageEditor/stack/editorRequests'
import { settleEditorEdits } from '../imageEditor/stack/editorSaves'

const props = defineProps<{ assetId: string }>()

const revisionId = ref(takeEditorRequest(props.assetId)?.revisionId)
const open = ref(true)
let active = true
let restarting = false

async function restart(next: string | undefined) {
  revisionId.value = next
  open.value = false
  if (restarting) return
  restarting = true
  // Closing saves. The next editor may open the same stack, so it waits.
  await nextTick()
  await settleEditorEdits([props.assetId]).catch(() => {})
  restarting = false
  if (active) open.value = true
}

watch(editorRequests, () => {
  const request = takeEditorRequest(props.assetId)
  if (request && request.revisionId !== revisionId.value) void restart(request.revisionId)
})

onActivated(() => {
  active = true
  if (!restarting) open.value = true
})
onDeactivated(() => { active = false })
</script>
