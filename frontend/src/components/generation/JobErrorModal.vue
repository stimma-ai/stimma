<template>
  <Modal
    :show="show"
    size="custom"
    custom-class="max-w-2xl w-full"
    :close-on-esc="false"
    @close="close"
  >
    <template #header>
      <div class="flex items-center justify-between">
        <div class="flex items-center gap-3">
          <div class="w-8 h-8 rounded-full bg-red-500/20 flex items-center justify-center">
            <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20" fill="currentColor" class="w-icon-nav h-icon-nav text-red-500">
              <path fill-rule="evenodd" d="M18 10a8 8 0 11-16 0 8 8 0 0116 0zm-8-5a.75.75 0 01.75.75v4.5a.75.75 0 01-1.5 0v-4.5A.75.75 0 0110 5zm0 10a1 1 0 100-2 1 1 0 000 2z" clip-rule="evenodd" />
            </svg>
          </div>
          <h3 class="text-lg font-semibold text-content">Job Failed</h3>
        </div>
        <IconButton aria-label="Close" title="Close" @click="close">
          <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20" fill="currentColor" class="w-icon-nav h-icon-nav">
            <path d="M6.28 5.22a.75.75 0 00-1.06 1.06L8.94 10l-3.72 3.72a.75.75 0 101.06 1.06L10 11.06l3.72 3.72a.75.75 0 101.06-1.06L11.06 10l3.72-3.72a.75.75 0 00-1.06-1.06L10 8.94 6.28 5.22z" />
          </svg>
        </IconButton>
      </div>
    </template>

    <!-- Body -->
    <div class="px-6 py-4 space-y-4 select-text">
            <!-- Error Message -->
            <div class="bg-red-500/10 border border-red-500/30 rounded-lg p-4">
              <div class="flex items-center justify-between mb-1">
                <div class="text-xs text-red-500 font-semibold">Error</div>
                <button
                  @click="copyError"
                  class="text-red-500 hover:text-red-600 transition-colors p-1 -m-1"
                  title="Copy error"
                >
                  <svg v-if="!copied" xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor" class="w-4 h-4">
                    <path stroke-linecap="round" stroke-linejoin="round" d="M15.75 17.25v3.375c0 .621-.504 1.125-1.125 1.125h-9.75a1.125 1.125 0 0 1-1.125-1.125V7.875c0-.621.504-1.125 1.125-1.125H6.75a9.06 9.06 0 0 1 1.5.124m7.5 10.376h3.375c.621 0 1.125-.504 1.125-1.125V11.25c0-4.46-3.243-8.161-7.5-8.876a9.06 9.06 0 0 0-1.5-.124H9.375c-.621 0-1.125.504-1.125 1.125v3.5m7.5 10.375H9.375a1.125 1.125 0 0 1-1.125-1.125v-9.25m12 6.625v-1.875a3.375 3.375 0 0 0-3.375-3.375h-1.5a1.125 1.125 0 0 1-1.125-1.125v-1.5a3.375 3.375 0 0 0-3.375-3.375H9.75" />
                  </svg>
                  <svg v-else xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor" class="w-4 h-4 text-green-500">
                    <path stroke-linecap="round" stroke-linejoin="round" d="m4.5 12.75 6 6 9-13.5" />
                  </svg>
                </button>
              </div>
              <div class="text-red-500 text-sm font-mono break-words">{{ job?.error || 'Unknown error' }}</div>
            </div>

            <!-- Job Details -->
            <KeyValueList :rows="jobDetailRows" />

            <!-- Prompt (collapsible if long) -->
            <div v-if="params?.prompt && !isScrubbed">
              <div class="text-ctl font-semibold text-content-secondary mb-2">Prompt</div>
              <div class="bg-base rounded-lg p-3 text-sm text-content-secondary max-h-32 overflow-y-auto">
                {{ params.prompt }}
              </div>
            </div>
    </div>

    <template #footer>
      <Button variant="secondary" @click="dismiss">
        Dismiss
      </Button>
      <Button v-if="canRetry" variant="primary" @click="retry">
        <template #icon>
          <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20" fill="currentColor" class="w-4 h-4">
            <path fill-rule="evenodd" d="M15.312 11.424a5.5 5.5 0 01-9.201 2.466l-.312-.311h2.433a.75.75 0 000-1.5H3.989a.75.75 0 00-.75.75v4.242a.75.75 0 001.5 0v-2.43l.31.31a7 7 0 0011.712-3.138.75.75 0 00-1.449-.39zm1.23-3.723a.75.75 0 00.219-.53V2.929a.75.75 0 00-1.5 0v2.43l-.31-.31A7 7 0 003.239 8.188a.75.75 0 101.448.389A5.5 5.5 0 0113.89 6.11l.311.31h-2.432a.75.75 0 000 1.5h4.243a.75.75 0 00.53-.219z" clip-rule="evenodd" />
          </svg>
        </template>
        Retry
      </Button>
    </template>
  </Modal>
</template>

<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import { copyToClipboard } from '../../utils/clipboard'
import { useWebSocket } from '../../composables/useWebSocket'
import { getCurrentProfileId } from '../../composables/useProfile'
import KeyValueList, { type KeyValueRow } from '../ui/KeyValueList.vue'
import Modal from '../ui/Modal.vue'
import IconButton from '../ui/IconButton.vue'
import Button from '../ui/Button.vue'

interface Job {
  id: number
  status: string
  batch_id?: string | null
  model_name?: string
  error?: string
  parameters?: string
  inputs_scrubbed?: boolean
  created_at?: string
}

const props = defineProps<{
  show: boolean
  job: Job | null
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'retry', jobId: number): void
  (e: 'dismiss', jobId: number): void
}>()

const copied = ref(false)
const liveScrubbed = ref(false)

watch(
  [() => props.job?.id, () => props.show],
  () => {
    liveScrubbed.value = false
  },
)

watch(
  () => props.job?.status,
  (status) => {
    if (props.show && status && status !== 'failed' && status !== 'cancelled') {
      emit('close')
    }
  },
)

const { on: onWebSocketEvent } = useWebSocket()
const unsubBatchCompleted = onWebSocketEvent('batch_completed', (data: any) => {
  const current = props.job
  if (!current) return
  if (data?.profile_id && data.profile_id !== getCurrentProfileId()) return
  if (Array.isArray(data?.scrubbed_job_ids)) {
    if (data.scrubbed_job_ids.includes(current.id)) {
      liveScrubbed.value = true
    }
    return
  }
  if (
    current.batch_id &&
    data?.batch_id === current.batch_id &&
    (current.status === 'failed' || current.status === 'cancelled')
  ) {
    liveScrubbed.value = true
  }
})
const unsubJobsScrubbed = onWebSocketEvent('generation_jobs_scrubbed', (data: any) => {
  const current = props.job
  if (!current) return
  if (data?.profile_id && data.profile_id !== getCurrentProfileId()) return
  if (Array.isArray(data?.job_ids) && data.job_ids.includes(current.id)) {
    liveScrubbed.value = true
  }
})
const unsubJobCancelled = onWebSocketEvent('generation_job_cancelled', (data: any) => {
  const current = props.job
  if (!current || data?.job?.id !== current.id) return
  if (data.job.inputs_scrubbed) {
    liveScrubbed.value = true
    return
  }
  if (typeof data.job.parameters === 'string') {
    try {
      const parsed = JSON.parse(data.job.parameters)
      if (parsed && parsed._scrubbed === true) liveScrubbed.value = true
    } catch {
      // ignore
    }
  }
})
const closeIfRequeued = (data: any) => {
  const current = props.job
  if (!props.show || !current || data?.job?.id !== current.id) return
  if (data.job.status && data.job.status !== 'failed' && data.job.status !== 'cancelled') {
    emit('close')
  }
}
const unsubJobQueued = onWebSocketEvent('generation_job_queued', closeIfRequeued)
const unsubJobStarted = onWebSocketEvent('generation_job_started', closeIfRequeued)
const unsubJobCompleted = onWebSocketEvent('generation_job_completed', closeIfRequeued)
onUnmounted(() => {
  unsubBatchCompleted()
  unsubJobsScrubbed()
  unsubJobCancelled()
  unsubJobQueued()
  unsubJobStarted()
  unsubJobCompleted()
})

async function copyError() {
  const errorText = props.job?.error || 'Unknown error'
  const success = await copyToClipboard(errorText)
  if (success) {
    copied.value = true
    setTimeout(() => {
      copied.value = false
    }, 2000)
  }
}

const params = computed(() => {
  if (!props.job?.parameters) return null
  try {
    return JSON.parse(props.job.parameters)
  } catch {
    return null
  }
})

const isScrubbed = computed(() => {
  if (liveScrubbed.value) return true
  if (props.job?.inputs_scrubbed) return true
  if (params.value && params.value._scrubbed === true) return true
  return false
})

const canRetry = computed(() => {
  if (!props.job) return false
  if (props.job.status !== 'failed' && props.job.status !== 'cancelled') return false
  // A failed submit's tile has no job to requeue.
  if (typeof props.job.id === 'string') return false
  return !isScrubbed.value
})

const jobDetailRows = computed<KeyValueRow[]>(() => {
  const rows: KeyValueRow[] = [
    ...(typeof props.job?.id === 'number' ? [{ label: 'Job ID', value: `#${props.job.id}` }] : []),
    { label: 'Tool', value: props.job?.model_name || 'N/A', mono: false },
  ]
  if (!isScrubbed.value && params.value?.width && params.value?.height) {
    rows.push({ label: 'Dimensions', value: `${params.value.width} × ${params.value.height}`, mono: false })
  }
  if (!isScrubbed.value && params.value?.seed) {
    rows.push({ label: 'Seed', value: params.value.seed })
  }
  if (props.job?.created_at) {
    rows.push({ label: 'Submitted', value: formatTime(props.job.created_at), mono: false })
  }
  return rows
})

function formatTime(isoString: string): string {
  const date = new Date(isoString)
  return date.toLocaleString()
}

function close() {
  emit('close')
}

function retry() {
  if (props.job) {
    emit('retry', props.job.id)
  }
}

function dismiss() {
  if (props.job) {
    emit('dismiss', props.job.id)
  }
}
</script>
