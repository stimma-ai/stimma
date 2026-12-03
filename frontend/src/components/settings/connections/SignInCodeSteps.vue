<script setup lang="ts">
// Paste back what the sign-in page shows: a code, or the address the browser
// lands on. Without a browser here (headless), the link opens on another device.
import { ref } from 'vue'
import { openSignInPage } from '../../../composables/useAIConnections'
import Button from '../../ui/Button.vue'

const props = defineProps<{
  authUrl: string | null | undefined
  input: { kind: 'code' | 'url'; prompt: string }
  headless: boolean
  /** What the program said about the last attempt (a wrong address, say). */
  message?: string | null
}>()
const emit = defineEmits<{ submit: [text: string]; cancel: [] }>()

const pasted = ref('')
const copied = ref(false)
const submitting = ref(false)

async function copyLink() {
  if (!props.authUrl) return
  try {
    await navigator.clipboard.writeText(props.authUrl)
    copied.value = true
    setTimeout(() => { copied.value = false }, 2000)
  } catch { /* clipboard unavailable; the link is on screen */ }
}

async function submit() {
  const text = pasted.value.trim()
  if (!text || submitting.value) return
  submitting.value = true
  try {
    emit('submit', text)
  } finally {
    setTimeout(() => { submitting.value = false }, 800)
  }
}
</script>

<template>
  <div data-testid="sign-in-steps">
    <div v-if="!headless">
      <div class="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-content-secondary">
        Complete sign-in in your browser.
        <button v-if="authUrl" type="button" class="text-content-tertiary underline underline-offset-2 hover:text-content" @click="openSignInPage(authUrl)">Open again</button>
      </div>
      <div class="mt-4 text-[13px] font-medium text-content">{{ input.prompt }}</div>
      <div class="mt-2 flex max-w-md items-center gap-2">
        <input
          v-model="pasted"
          autocomplete="off"
          spellcheck="false"
          data-testid="sign-in-paste"
          class="min-w-0 flex-1 rounded-md bg-field px-3 py-2 font-mono text-xs text-content outline-none placeholder:text-content-muted focus-visible:ring-2 ring-accent/60"
          @keydown.enter="submit"
        />
        <Button size="sm" :disabled="!pasted.trim()" :loading="submitting" @click="submit">Connect</Button>
      </div>
    </div>
    <ol v-else class="space-y-6">
      <li class="flex gap-4">
        <span class="mt-0.5 flex h-6 w-6 shrink-0 items-center justify-center rounded-full bg-accent text-xs font-semibold text-accent-on">1</span>
        <div class="min-w-0 flex-1">
          <div class="text-[13px] font-medium text-content">Open this link on another device and sign in</div>
          <div class="mt-2 flex items-center gap-2">
            <code class="min-w-0 flex-1 truncate rounded-md bg-field px-3 py-2 font-mono text-xs text-content-secondary" :title="authUrl || ''">{{ authUrl }}</code>
            <Button size="sm" variant="secondary" @click="copyLink">{{ copied ? 'Copied' : 'Copy' }}</Button>
          </div>
        </div>
      </li>
      <li class="flex gap-4">
        <span class="mt-0.5 flex h-6 w-6 shrink-0 items-center justify-center rounded-full bg-overlay-subtle text-xs font-semibold text-content-muted">2</span>
        <div class="min-w-0 flex-1">
          <template v-if="input.kind === 'url'">
            <div class="text-[13px] font-medium text-content">Paste the address you land on</div>
            <p class="mt-1 text-xs text-content-tertiary">The page won't load. Copy its address anyway.</p>
          </template>
          <div v-else class="text-[13px] font-medium text-content">{{ input.prompt || 'Paste the code' }}</div>
          <div class="mt-2 flex items-center gap-2">
            <input
              v-model="pasted"
              :placeholder="input.kind === 'url' ? 'http://127.0.0.1:1455/auth/callback?code=…' : ''"
              autocomplete="off"
              spellcheck="false"
              data-testid="sign-in-paste"
              class="min-w-0 flex-1 rounded-md bg-field px-3 py-2 font-mono text-xs text-content outline-none placeholder:text-content-muted focus-visible:ring-2 ring-accent/60"
              @keydown.enter="submit"
            />
            <Button size="sm" :disabled="!pasted.trim()" :loading="submitting" @click="submit">Connect</Button>
          </div>
        </div>
      </li>
    </ol>
    <p v-if="input.kind === 'url' && message" class="mt-3 text-xs text-red-400">{{ message }}</p>
    <button type="button" class="mt-4 text-xs text-content-tertiary transition-colors duration-150 hover:text-content" @click="emit('cancel')">Cancel</button>
  </div>
</template>
