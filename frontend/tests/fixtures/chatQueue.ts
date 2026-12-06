import { createApp, h, ref } from 'vue'
import { createRouter, createMemoryHistory, RouterView } from 'vue-router'
import ChatView from '../../src/views/ChatView.vue'
import { setFollowupMode } from '../../src/composables/useFollowupMode'
import { setCurrentProfileId, useProfile } from '../../src/composables/useProfile'
import { useFlowReferences } from '../../src/composables/useFlowReferences'
import { useWebSocket } from '../../src/composables/useWebSocket'
import {
  beginHydration,
  detachProfile,
  getDoc,
  installSnapshot,
  isWorkspaceReadyFor,
  useLocalStorageOnly,
} from '../../src/utils/workspaceStore'

const router = createRouter({
  history: createMemoryHistory(),
  routes: [
    { path: '/chat/:id', component: ChatView },
    { path: '/browse', component: { render: () => h('div', 'Browse') } },
  ],
})

const dockChatId = ref<number | null>(null)

;(window as any).queueTest = {
  router,
  setFollowupMode,
  setCurrentProfileId,
  useProfile,
  useFlowReferences,
  useWebSocket,
  beginHydration,
  detachProfile,
  getDoc,
  installSnapshot,
  isWorkspaceReadyFor,
  useLocalStorageOnly,
  setDockChatId: (id: number | null) => { dockChatId.value = id },
}

const app = createApp({
  render: () => h('div', [
    h(RouterView),
    dockChatId.value != null
      ? h('div', { 'data-dock-host': 'true' }, [
        h(ChatView, { chatId: dockChatId.value, docked: true, dockWin: 'open' }),
      ])
      : null,
  ]),
})
app.use(router)
router.push('/chat/1').then(() => app.mount('#app'))
