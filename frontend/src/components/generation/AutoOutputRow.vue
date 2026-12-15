<script setup lang="ts">
// "New outputs": what happens automatically to everything this tool makes.
// Auto-markers and auto-delete sit together, always visible, under a label that
// says their scope. The heart and bookmark under the result act on that one
// result; these act on every run from here on.
//
// When the input is a library item, a version button leads the row: on, each
// result becomes the item's next version (the button names its number). A new
// version keeps the item's own markers and is never auto-deleted, so while it
// is on the row is just "New version" and the button; auto-markers and
// auto-delete leave and come back, as they were, when it goes off.
import { computed } from 'vue'
import { TrashIcon, Square2StackIcon } from '@heroicons/vue/24/outline'
import AutoMarkPicker from './AutoMarkPicker.vue'
import AutoDeletePicker from '../AutoDeletePicker.vue'

interface Marker { id: number; name: string; icon_svg: string; color: string }

const props = defineProps<{
  markers: Marker[]
  autoMarkerIds: number[]
  autoDelete: string
  /** Compact layouts: auto-delete's long list of durations lives in the run
   *  sheet, so its button opens that sheet. */
  sheet?: boolean
  /** The version the next result would become; null when the input can't take one. */
  nextVersion?: number | null
  versionMode?: boolean
  /** Forever is running: the choice waits until it stops. */
  versionLocked?: boolean
}>()
const emit = defineEmits<{
  'update:autoMarkerIds': [value: number[]]
  'update:autoDelete': [value: string]
  'update:versionMode': [value: boolean]
  configure: []
}>()

const deleteArmed = computed(() => props.autoDelete !== 'never')
const versionable = computed(() => props.nextVersion != null)
const versioning = computed(() => versionable.value && !!props.versionMode)
const versionTitle = computed(() => props.versionLocked
  ? 'Stop Forever to change this'
  : versioning.value
    ? `Each result becomes version ${props.nextVersion}`
    : `Make the result version ${props.nextVersion}`)
</script>

<template>
  <div role="group" aria-label="New outputs" class="mb-3 flex min-h-8 items-center gap-2 coarse:mb-1 coarse:min-h-11">
    <span class="text-ctl font-semibold text-content-secondary">{{ versioning ? 'New version' : 'New outputs' }}</span>
    <div class="-mr-2 ml-auto flex min-w-0 flex-wrap items-center justify-end gap-1">
      <button
        v-if="versionable"
        type="button"
        data-testid="save-as-version"
        class="flex h-7 items-center gap-1 rounded-md px-1.5 font-mono text-xs tabular-nums transition-colors focus-visible:outline-none focus-visible:ring-2 ring-accent/60 disabled:cursor-not-allowed disabled:opacity-45 coarse:h-11 coarse:px-2.5"
        :class="versioning ? 'bg-overlay-light text-accent-hi' : 'text-content-secondary hover:bg-overlay-subtle hover:text-content'"
        :aria-pressed="versioning"
        :aria-label="`Version ${nextVersion}`"
        :title="versionTitle"
        :disabled="versionLocked"
        @click="emit('update:versionMode', !versioning)"
      >
        <Square2StackIcon class="h-icon-nav w-icon-nav" aria-hidden="true" />
        v{{ nextVersion }}
      </button>
      <template v-if="!versioning">
      <span v-if="versionable" class="mx-0.5 h-4 w-px bg-edge-subtle" aria-hidden="true"></span>
      <AutoMarkPicker
        :markers="markers"
        :model-value="autoMarkerIds"
        @update:model-value="emit('update:autoMarkerIds', $event)"
      />
      <button
        v-if="sheet"
        type="button"
        class="flex h-11 min-w-11 items-center justify-center gap-1.5 rounded-md px-2 text-xs font-medium transition-colors"
        :class="deleteArmed ? 'text-accent-hi' : 'text-content-secondary'"
        :aria-label="deleteArmed ? `Auto-delete after ${autoDelete}` : 'Auto-delete off'"
        @click="emit('configure')"
      >
        <TrashIcon class="h-icon-nav w-icon-nav" aria-hidden="true" />
        <span v-if="deleteArmed" class="font-mono tabular-nums">{{ autoDelete }}</span>
      </button>
      <AutoDeletePicker
        v-else
        size="small"
        :model-value="autoDelete"
        @update:model-value="emit('update:autoDelete', $event)"
      />
      </template>
    </div>
  </div>
</template>
