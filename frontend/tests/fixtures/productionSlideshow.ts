import { createApp, h, ref } from 'vue'
import { createRouter, createMemoryHistory } from 'vue-router'
import SlideshowMode from '../../src/components/SlideshowMode.vue'
import { loadProductionsPreference } from '../../src/production/useExperimentalProductions'
import { useToasts } from '../../src/composables/useToasts'
import '../../src/style.css'

// The slideshow over the items the test sets, with the app's tool route.
const items = ref((window as any).slideshowItems)
const router = createRouter({ history: createMemoryHistory(), routes: [
  { path: '/', component: { render: () => null } },
  { path: '/tools/:fullToolId(.*)', name: 'tool', component: { render: () => null } },
] })
;(window as any).slideshow = { path: () => router.currentRoute.value.path, toasts: () => useToasts().toasts.value.map((toast: any) => toast.message) }
const app = createApp({ render: () => h(SlideshowMode, { items: items.value }) })
app.use(router)
void Promise.all([loadProductionsPreference(), router.push('/')]).then(() => app.mount('#app'))
