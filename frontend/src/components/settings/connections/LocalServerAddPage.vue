<script setup lang="ts">
// Add a local model server by its address. Stimma never looks for servers, on
// this computer or the network.
import { ref } from 'vue'
import { useLocalModels, errorDetail } from '../../../composables/useLocalModels'
import { useViewport } from '../../../composables/useViewport'
import Button from '../../ui/Button.vue'
import ConnectionHeader from './ConnectionHeader.vue'

const emit = defineEmits<{ back: []; open: [providerId: string] }>()

const { addServer, servedModels, check } = useLocalModels()
const { allowsAutofocus } = useViewport()
const address = ref('')
const apiKey = ref('')
const showKey = ref(false)
const connecting = ref(false)
const error = ref('')

// A server with a single model: turn it on now. Its check runs as if switched
// on by hand (one model, never the whole list), and the server's page shows it.
async function checkOnlyModel(providerId: string) {
  try {
    const models = await servedModels(providerId)
    if (models.length === 1) await check(providerId, models[0], { turnOn: true })
  } catch {
    // The server's page lists the models and shows any failure.
  }
}

async function connect() {
  if (!address.value.trim() || connecting.value) return
  connecting.value = true
  error.value = ''
  try {
    const provider = await addServer(address.value, apiKey.value)
    emit('open', provider.id)
    void checkOnlyModel(provider.id)
  } catch (err) {
    error.value = errorDetail(err, 'Could not reach that server.')
  } finally {
    connecting.value = false
  }
}
</script>

<template>
  <div class="max-w-[640px]" data-testid="local-add-page">
    <ConnectionHeader title="Local models" icon="local" @back="emit('back')" />
    <p class="text-sm text-content-secondary">Ollama, LM Studio, vLLM, llama.cpp, or any OpenAI-compatible server.</p>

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
  </div>
</template>
