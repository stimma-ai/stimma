<script setup lang="ts">
// Add a local model server by its address. Stimma never looks for servers, on
// this computer or the network. A server with one model has it tested and
// turned on now; with several, the person picks one. For another model from
// the same server, add it again and pick again.
import { ref } from 'vue'
import { errorDetail, type ServedModel } from '../../../composables/useLocalModels'
import { useLocalServerSetup } from '../../../composables/useLocalServerSetup'
import { useViewport } from '../../../composables/useViewport'
import Button from '../../ui/Button.vue'
import ConnectionHeader from './ConnectionHeader.vue'
import LocalModelChoice from './LocalModelChoice.vue'

const emit = defineEmits<{ back: []; open: [providerId: string] }>()

const setup = useLocalServerSetup()
const { allowsAutofocus } = useViewport()
const address = ref('')
const apiKey = ref('')
const showKey = ref(false)
const connecting = ref(false)
const error = ref('')
// Several models: the server whose model is being chosen.
const choosing = ref<null | { providerId: string; created: boolean; models: ServedModel[] }>(null)

async function connect() {
  if (!address.value.trim() || connecting.value) return
  connecting.value = true
  error.value = ''
  try {
    const result = await setup.add(address.value, apiKey.value)
    if (result.choose) choosing.value = { providerId: result.provider.id, created: result.created, models: result.served }
    else emit('open', result.provider.id)
  } catch (err) {
    error.value = errorDetail(err, 'Could not reach that server.')
  } finally {
    connecting.value = false
  }
}

function pick(model: ServedModel) {
  const providerId = choosing.value?.providerId
  if (!providerId) return
  choosing.value = null
  void setup.use(providerId, model).catch(() => {})
  emit('open', providerId)
}

// Nothing chosen: a server added just now goes again.
async function cancelChoice() {
  const current = choosing.value
  choosing.value = null
  if (current?.created) await setup.dismiss(current.providerId).catch(() => {})
}
</script>

<template>
  <div class="max-w-[640px]" data-testid="local-add-page">
    <ConnectionHeader title="Local models" icon="local" @back="emit('back')" />
    <p class="text-sm text-content-secondary">Ollama, LM Studio, vLLM, llama.cpp, or any OpenAI-compatible server.</p>

    <div v-if="choosing" class="mt-7">
      <LocalModelChoice :provider-id="choosing.providerId" :models="choosing.models" @pick="pick" @cancel="cancelChoice" />
    </div>

    <template v-else>
      <h4 class="mt-7 text-xs font-semibold text-content-secondary">Server address</h4>
      <div class="mt-2 flex items-center gap-2">
        <input
          v-model="address"
          :disabled="connecting"
          :autofocus="allowsAutofocus"
          placeholder="192.168.1.20:1234"
          autocomplete="off"
          spellcheck="false"
          data-testid="local-address"
          class="min-w-0 flex-1 rounded-md bg-field px-3 py-2 font-mono text-xs text-content outline-none placeholder:text-content-muted focus-visible:ring-2 ring-accent/60 disabled:opacity-50"
          @keydown.enter="connect"
        />
        <Button size="sm" :disabled="!address.trim()" :loading="connecting" data-testid="local-connect" @click="connect">Connect</Button>
      </div>
      <input
        v-if="showKey"
        v-model="apiKey"
        type="password"
        autocomplete="off"
        placeholder="API key"
        class="mt-2 w-full rounded-md bg-field px-3 py-2 font-mono text-xs text-content outline-none placeholder:text-content-muted focus-visible:ring-2 ring-accent/60"
        @keydown.enter="connect"
      />
      <button v-else type="button" class="mt-2 text-[11px] text-content-tertiary transition-colors duration-150 hover:text-content" @click="showKey = true">Add an API key</button>
      <p v-if="error" class="mt-3 text-xs text-red-400">{{ error }}</p>
    </template>
  </div>
</template>
