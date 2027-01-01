import { createApp, h, ref, vShow, withDirectives } from 'vue'
import { createRouter, createMemoryHistory } from 'vue-router'
import ProviderManagerButton from '../../src/components/ProviderManagerButton.vue'
import ToastContainer from '../../src/components/ToastContainer.vue'
import { initApiConfig } from '../../src/apiConfig'
import { addToast } from '../../src/composables/useToasts'
import '../../src/style.css'

// A scripted server socket: the test pushes broadcasts.
const sockets: FakeSocket[] = []
class FakeSocket {
  static CONNECTING = 0
  static OPEN = 1
  static CLOSING = 2
  static CLOSED = 3
  readyState = 0
  onopen: (() => void) | null = null
  onmessage: ((event: { data: string }) => void) | null = null
  onclose: (() => void) | null = null
  onerror: ((error: unknown) => void) | null = null
  constructor() {
    sockets.push(this)
    setTimeout(() => { this.readyState = 1; this.onopen?.() }, 0)
  }
  send() {}
  close() { this.readyState = 3 }
}
;(window as any).WebSocket = FakeSocket

// The header the manager button lives in; phones hide it under the slideshow.
const headerShown = ref(true)
;(window as any).providerToastTest = {
  addToast,
  hideHeader() { headerShown.value = false },
  socketCount: () => sockets.length,
  serverEvent(event: string, data = {}) {
    sockets[sockets.length - 1]?.onmessage?.({ data: JSON.stringify({ event, data }) })
  },
}

const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', name: 'tool', component: { render: () => null } }] })
const app = createApp({ render: () => h('div', { class: 'h-screen bg-base' }, [
  withDirectives(h('header', { class: 'flex justify-end px-4 h-14 items-center' }, [h(ProviderManagerButton)]), [[vShow, headerShown.value]]),
  h(ToastContainer),
]) })
app.use(router)
initApiConfig().then(() => router.push('/')).then(() => app.mount('#app'))
