import { createApp, h, KeepAlive } from 'vue'
import { createRouter, createMemoryHistory, RouterView } from 'vue-router'
import LineageView from '../../src/views/LineageView.vue'
import { useWebSocket } from '../../src/composables/useWebSocket'
import { publishEditorLivePreview } from '../../src/imageEditor/liveEditorPreview'
import '../../src/style.css'

const router = createRouter({ history: createMemoryHistory(), routes: [
  { path: '/', name: 'home', component: { render: () => h('div', 'Home') } },
  { path: '/lineage/:mediaId', name: 'lineage', component: LineageView, props: true },
] })
;(window as any).lineageRoute = () => router.currentRoute.value.fullPath
// Pixels of an Asset that is open in the image editor.
;(window as any).editAsset = (id: number) => {
  const canvas = document.createElement('canvas')
  canvas.width = canvas.height = 8
  canvas.getContext('2d')!.fillRect(0, 0, 8, 8)
  publishEditorLivePreview(id, canvas)
}
useWebSocket().connect()
const app = createApp({ render: () => h('div', { style: { height: '100vh' } }, [
  h(RouterView, null, { default: ({ Component, route }: any) => h(KeepAlive, null, { default: () => Component && h(Component, { key: route.fullPath }) }) }),
]) })
app.use(router)
router.push('/lineage/3').then(() => app.mount('#app'))
