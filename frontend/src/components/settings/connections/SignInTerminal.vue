<script setup lang="ts">
// A headless sign-in that runs the vendor's own program: its sign-in prompt in
// a small terminal. Keystrokes and the pasted code go to that program over the
// session's socket; Stimma never reads them.
import { onBeforeUnmount, onMounted, ref } from 'vue'
import '@xterm/xterm/css/xterm.css'
import { terminalSocketUrl } from '../../../composables/useAIConnections'

const props = defineProps<{ sessionId: string; program: string; authUrl?: string | null }>()

const host = ref<HTMLElement | null>(null)
const copied = ref(false)
const closed = ref(false)
let socket: WebSocket | null = null
let term: any = null
let fit: any = null
let resizeObserver: ResizeObserver | null = null

function themeColors() {
  const css = getComputedStyle(document.documentElement)
  const rgb = (name: string, fallback: string) => {
    const value = css.getPropertyValue(name).trim()
    return value ? `rgb(${value.replace(/\s+/g, ',')})` : fallback
  }
  return {
    background: rgb('--color-matte-rgb', '#07080a'),
    foreground: rgb('--color-text-secondary-rgb', '#c9ccd3'),
    cursor: rgb('--color-accent-rgb', '#12a696'),
    selectionBackground: 'rgba(129, 140, 248, 0.35)',
  }
}

async function copyLink() {
  if (!props.authUrl) return
  try {
    await navigator.clipboard.writeText(props.authUrl)
    copied.value = true
    setTimeout(() => { copied.value = false }, 2000)
  } catch { /* clipboard unavailable; the link is in the terminal */ }
}

onMounted(async () => {
  const [{ Terminal }, { FitAddon }] = await Promise.all([import('@xterm/xterm'), import('@xterm/addon-fit')])
  if (!host.value) return
  term = new Terminal({
    convertEol: true,
    cursorBlink: true,
    fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
    fontSize: 12,
    lineHeight: 1.35,
    rows: 12,
    theme: themeColors(),
  })
  fit = new FitAddon()
  term.loadAddon(fit)
  term.open(host.value)
  const sendSize = () => {
    if (socket?.readyState === WebSocket.OPEN && term) socket.send(JSON.stringify({ resize: [term.cols, term.rows] }))
  }
  try { fit.fit() } catch { /* hidden while mounting */ }
  resizeObserver = new ResizeObserver(() => {
    try { fit?.fit() } catch { /* ignore */ }
    sendSize()
  })
  resizeObserver.observe(host.value)

  socket = new WebSocket(terminalSocketUrl(props.sessionId))
  socket.binaryType = 'arraybuffer'
  socket.onopen = sendSize
  socket.onmessage = (event) => {
    term?.write(typeof event.data === 'string' ? event.data : new Uint8Array(event.data))
  }
  socket.onclose = () => { closed.value = true }
  const encoder = new TextEncoder()
  term.onData((data: string) => {
    if (socket?.readyState === WebSocket.OPEN) socket.send(encoder.encode(data))
  })
  term.focus()
})

onBeforeUnmount(() => {
  resizeObserver?.disconnect()
  try { socket?.close() } catch { /* already closed */ }
  term?.dispose()
})
</script>

<template>
  <div class="overflow-hidden rounded-lg border border-edge bg-matte" data-testid="sign-in-terminal">
    <div class="flex items-center gap-2 border-b border-edge-subtle px-3 py-1.5">
      <span class="text-[11px] text-content-tertiary">{{ program }}</span>
      <button
        v-if="authUrl"
        type="button"
        class="ml-auto rounded-md px-1.5 py-0.5 text-[11px] text-content-tertiary transition-colors duration-150 hover:bg-overlay-subtle hover:text-content focus-visible:outline-none focus-visible:ring-2 ring-accent/60"
        @click="copyLink"
      >{{ copied ? 'Copied' : 'Copy link' }}</button>
    </div>
    <div ref="host" class="h-[220px] px-2 py-2" @click="term?.focus()" />
  </div>
</template>
