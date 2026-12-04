<script setup lang="ts">
// The form for adding a generation-tool server: ComfyUI (with its setup
// steps) or any STP server. One action checks the connection and, when it
// works, hands the provider to the surface (`connected`), which adds it and
// decides where to go next. A failed check stays here, said plainly. Nothing
// is added by leaving the form.
import { computed, ref, watch } from 'vue'
import axios from 'axios'
import { getApiBase } from '../../../apiConfig'
import { DEFAULT_COMFYUI_STP_URL, nextComfyUIIdentity } from '../../../utils/toolProviderBrands'
import { formatToolProviderConnectionError } from '../../../utils/toolProviderErrors'
import { parseArgs } from '../../../utils/shellArgs'
import Button from '../../ui/Button.vue'

export interface ToolProviderConfig {
  id: string
  name: string
  type: 'websocket' | 'stdio'
  url?: string
  auth_token?: string
  command?: string
  args?: string[]
  working_dir?: string
}

const props = defineProps<{
  mode: 'comfy' | 'custom'
  providers: Array<{ id?: string | null; name?: string | null }>
  comfyDocsUrl?: string
}>()
const emit = defineEmits<{
  connected: [config: ToolProviderConfig, result: { tool_count?: number | null }]
  cancel: []
  'open-docs': []
}>()

const form = ref({
  type: 'websocket' as 'websocket' | 'stdio',
  name: '',
  command: '',
  args: '',
  working_dir: '',
  url: props.mode === 'comfy' ? DEFAULT_COMFYUI_STP_URL : '',
  auth_token: '',
})
const checking = ref(false)
const failure = ref<{ title: string; message: string } | null>(null)

// A changed field makes an earlier failure stale.
watch(form, () => { failure.value = null }, { deep: true })

function slug(name: string) {
  return name.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '')
}
const nameTaken = computed(() => {
  const name = form.value.name.trim().toLowerCase()
  return Boolean(name) && props.providers.some(provider => (provider.name || '').toLowerCase() === name)
})
const ready = computed(() => {
  if (props.mode === 'comfy') return Boolean(form.value.url.trim())
  if (!form.value.name.trim() || nameTaken.value) return false
  return form.value.type === 'stdio' ? Boolean(form.value.command.trim()) : Boolean(form.value.url.trim())
})

function config(): ToolProviderConfig {
  if (props.mode === 'comfy') {
    const identity = nextComfyUIIdentity(props.providers)
    return { id: identity.id, name: identity.name, type: 'websocket', url: form.value.url.trim() }
  }
  const name = form.value.name.trim()
  const result: ToolProviderConfig = { id: slug(name), name, type: form.value.type }
  if (form.value.type === 'stdio') {
    result.command = form.value.command.trim()
    const args = parseArgs(form.value.args)
    if (args.length) result.args = args
    if (form.value.working_dir.trim()) result.working_dir = form.value.working_dir.trim()
  } else {
    result.url = form.value.url.trim()
    if (form.value.auth_token) result.auth_token = form.value.auth_token
  }
  return result
}

/** Check the connection, then hand it over. False when it did not connect. */
async function submit(): Promise<boolean> {
  if (!ready.value || checking.value) return false
  checking.value = true
  failure.value = null
  const candidate = config()
  try {
    const body: Record<string, unknown> = { type: candidate.type }
    for (const key of ['url', 'auth_token', 'command', 'args', 'working_dir'] as const) {
      if (candidate[key] !== undefined) body[key] = candidate[key]
    }
    const { data } = await axios.post(`${getApiBase()}/tools/test-connection`, body)
    if (data?.success !== true) {
      failure.value = formatToolProviderConnectionError(data?.error, candidate.url)
      return false
    }
    emit('connected', candidate, { tool_count: data.tool_count ?? null })
    return true
  } catch (error: any) {
    failure.value = formatToolProviderConnectionError(error?.response?.data?.detail || error?.message, candidate.url)
    return false
  } finally {
    checking.value = false
  }
}

defineExpose({ submit })
</script>

<template>
  <div data-testid="tool-provider-form">
    <template v-if="mode === 'comfy'">
      <div class="space-y-1">
        <div class="flex gap-4 py-3">
          <span class="flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-accent/10 text-xs font-semibold text-accent-hi">1</span>
          <div class="min-w-0 flex-1">
            <div class="text-[13px] text-content">Install the Stimma extension in ComfyUI</div>
            <p class="mt-1 text-sm leading-6 text-content-tertiary">The extension lets Stimma discover and run your ComfyUI workflows.</p>
            <a :href="comfyDocsUrl" target="_blank" rel="noopener noreferrer" class="mt-2 inline-flex text-sm font-medium text-accent-hi hover:text-accent" @click.prevent="emit('open-docs')">Open the ComfyUI setup guide ↗</a>
          </div>
        </div>
        <div class="flex gap-4 py-3">
          <span class="flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-accent/10 text-xs font-semibold text-accent-hi">2</span>
          <div class="min-w-0 flex-1">
            <div class="text-[13px] text-content">Start ComfyUI</div>
            <p class="mt-1 text-sm leading-6 text-content-tertiary">Leave it running while Stimma connects.</p>
          </div>
        </div>
        <div class="flex gap-4 py-3">
          <span class="flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-accent/10 text-xs font-semibold text-accent-hi">3</span>
          <div class="min-w-0 flex-1">
            <div class="text-[13px] text-content">Connect</div>
            <label class="mt-4 block text-xs text-content-tertiary" for="comfy-address">ComfyUI address</label>
            <input id="comfy-address" v-model="form.url" type="text" spellcheck="false" data-testid="comfy-address" class="mt-1.5 w-full border border-edge bg-surface-raised px-3 py-2.5 font-mono text-sm text-content focus:border-accent focus:outline-none" @keydown.enter="submit" />
            <p class="mt-2 text-xs text-content-muted">The default works with ComfyUI running on this computer.</p>
          </div>
        </div>
      </div>
    </template>

    <div v-else class="space-y-5">
      <div>
        <label class="mb-1 block text-xs text-content-tertiary" for="stp-name">Name</label>
        <input id="stp-name" v-model="form.name" type="text" placeholder="My provider" data-testid="stp-name" class="w-full border border-edge bg-surface-raised px-3 py-2.5 text-sm text-content focus:border-accent focus:outline-none" />
        <p v-if="nameTaken" class="mt-1 text-xs text-red-500">A provider with this name already exists</p>
      </div>
      <div>
        <label class="mb-1 block text-xs text-content-tertiary">Connection</label>
        <div class="inline-flex border border-edge bg-surface-raised p-1 text-xs">
          <button type="button" class="px-3 py-1.5" :class="form.type === 'websocket' ? 'bg-accent/10 text-accent-hi' : 'text-content-tertiary'" @click="form.type = 'websocket'">WebSocket</button>
          <button type="button" class="px-3 py-1.5" :class="form.type === 'stdio' ? 'bg-accent/10 text-accent-hi' : 'text-content-tertiary'" @click="form.type = 'stdio'">Command</button>
        </div>
      </div>
      <template v-if="form.type === 'stdio'">
        <div><label class="mb-1 block text-xs text-content-tertiary">Command</label><input v-model="form.command" type="text" placeholder="/path/to/tool" class="w-full border border-edge bg-surface-raised px-3 py-2.5 text-sm text-content focus:border-accent focus:outline-none" /></div>
        <div><label class="mb-1 block text-xs text-content-tertiary">Arguments</label><input v-model="form.args" type="text" placeholder="--port 8080" class="w-full border border-edge bg-surface-raised px-3 py-2.5 font-mono text-sm text-content focus:border-accent focus:outline-none" /></div>
        <div><label class="mb-1 block text-xs text-content-tertiary">Working directory</label><input v-model="form.working_dir" type="text" placeholder="Optional" class="w-full border border-edge bg-surface-raised px-3 py-2.5 font-mono text-sm text-content focus:border-accent focus:outline-none" /></div>
      </template>
      <template v-else>
        <div><label class="mb-1 block text-xs text-content-tertiary" for="stp-url">WebSocket URL</label><input id="stp-url" v-model="form.url" type="text" placeholder="ws://localhost:9000/stp-v1" data-testid="stp-url" class="w-full border border-edge bg-surface-raised px-3 py-2.5 font-mono text-sm text-content focus:border-accent focus:outline-none" /></div>
        <div><label class="mb-1 block text-xs text-content-tertiary">Token</label><input v-model="form.auth_token" type="text" placeholder="Optional bearer token" class="w-full border border-edge bg-surface-raised px-3 py-2.5 font-mono text-sm text-content focus:border-accent focus:outline-none" /></div>
      </template>
    </div>

    <div v-if="failure" class="mt-5 flex items-start gap-3 rounded-lg bg-red-500/10 px-4 py-3.5" data-testid="tool-provider-failure">
      <svg class="mt-0.5 h-icon-nav w-icon-nav shrink-0 text-red-400" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.75">
        <path stroke-linecap="round" stroke-linejoin="round" d="M12 9v3.75m9-1.5a9 9 0 1 1-18 0 9 9 0 0 1 18 0Zm-9 5.25h.008v.008H12V16.5Z" />
      </svg>
      <div class="min-w-0">
        <p class="text-sm font-medium text-red-300">{{ failure.title }}</p>
        <p class="mt-0.5 text-xs leading-5 text-content-secondary">{{ failure.message }}</p>
      </div>
    </div>

    <div class="mt-6 flex items-center gap-3">
      <Button :disabled="!ready" :loading="checking" data-testid="tool-provider-connect" @click="submit">
        {{ checking ? 'Connecting…' : mode === 'comfy' ? 'Connect' : 'Add provider' }}
      </Button>
      <Button variant="ghost" :disabled="checking" @click="emit('cancel')">Cancel</Button>
    </div>
  </div>
</template>
