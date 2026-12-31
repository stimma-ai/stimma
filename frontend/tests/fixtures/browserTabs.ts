import { createApp, h, KeepAlive } from 'vue'
import { createRouter, createMemoryHistory, RouterView } from 'vue-router'
import BrowseGridView from '../../src/views/BrowseGridView.vue'
import SavedViewPage from '../../src/views/SavedViewPage.vue'
import CollectionDetailView from '../../src/views/CollectionDetailView.vue'
import { initApiConfig } from '../../src/apiConfig'
import { setCurrentProfileId } from '../../src/composables/useProfile'
import '../../src/style.css'

const sockets: QuietSocket[] = []
class QuietSocket {
  static CONNECTING = 0
  static OPEN = 1
  static CLOSING = 2
  static CLOSED = 3
  readyState = 0
  onopen: (() => void) | null = null
  onmessage: ((event: { data: string }) => void) | null = null
  onclose: (() => void) | null = null
  onerror: ((error: unknown) => void) | null = null
  constructor() { sockets.push(this); setTimeout(() => { this.readyState = 1; this.onopen?.() }, 0) }
  send() {}
  close() { this.readyState = 3 }
}
;(window as any).WebSocket = QuietSocket

// The browser screens under a real KeepAlive, keyed the way App.vue keys
// them: one cached instance per screen and per saved view / collection id.
const elsewhere = { render: () => h('div', { id: 'elsewhere' }, 'Elsewhere') }
const router = createRouter({ history: createMemoryHistory(), routes: [
  { path: '/browse', name: 'browse', component: BrowseGridView },
  { path: '/trash', name: 'trash', component: BrowseGridView, props: { isTrashMode: true } },
  { path: '/saved-view/:id', name: 'saved-view', component: SavedViewPage },
  { path: '/collections/:id', name: 'collection-detail', component: CollectionDetailView },
  { path: '/chat/:id', name: 'chat', component: elsewhere },
] })
function key(route: any) {
  if (route.name === 'saved-view') return `saved-view-${route.params.id}`
  if (route.name === 'collection-detail') return `collection-${route.params.id}`
  if (route.name === 'chat') return `chat-${route.params.id}`
  return route.name
}
;(window as any).browserTabsTest = { router, broadcast(event: string, data: unknown) {
  for (const socket of sockets) if (socket.readyState === 1) socket.onmessage?.({ data: JSON.stringify({ event, data }) })
} }
const app = createApp({ render: () => h('main', [h('div', { id: 'compact-header-title' }), h('div', { id: 'compact-header-actions' }), h(RouterView, null, {
  default: ({ Component, route }: any) => h(KeepAlive, null, { default: () => h(Component, { key: key(route) }) }),
})]) })
app.use(router)
setCurrentProfileId('profile-test')
const start = new URLSearchParams(location.search).get('start') || '/browse'
initApiConfig().then(() => router.push(start)).then(() => app.mount('#app'))
