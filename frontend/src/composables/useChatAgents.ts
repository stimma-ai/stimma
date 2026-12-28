import { onActivated, onDeactivated, onMounted, onUnmounted, ref, watch, type Ref } from 'vue'
import axios from 'axios'
import { useWebSocket } from './useWebSocket'
import { reportActionError } from './useToasts'
import { createLoadRetry } from '../utils/loadRetry.js'
import { withReadDeadline } from '../utils/readDeadline'

type Parent = { id: number; name: string }
export type ChatAgent = {
  task_id: number
  child_chat_id: number
  requester_id: number
  name: string
  model?: string
  status: string
  finished_at: string | null
  needs_approval?: boolean
  question?: { question?: string }
  summary?: string
  media_ids?: number[]
}

export function agentStatus(agent: Pick<ChatAgent, 'status' | 'needs_approval'>) {
  switch (agent.status) {
    case 'completed': return 'Done'
    case 'cancelled': return 'Stopped'
    case 'failed': return 'Failed'
    case 'waiting_for_user': return agent.needs_approval ? 'Needs approval' : 'Needs an answer'
    case 'waiting_for_children': return 'Waiting for agents'
    default: return 'Working'
  }
}

export function useChatAgents(id: Ref<number | null>) {
  const { on } = useWebSocket()
  const agents = ref<ChatAgent[]>([])
  const parent = ref<Parent | null>(null)
  const panelId = ref<number | null>(null)
  const stopping = ref(new Set<number>())
  let version = 0
  const subscriptions: Array<() => void> = []
  const retry = createLoadRetry(load)

  async function load() {
    const chatId = id.value
    if (!chatId || !subscriptions.length) return
    const request = ++version
    try {
      const { data } = await withReadDeadline(signal => axios.get(`/api/chats/${chatId}/agents`, { signal }))
      if (request !== version) return
      agents.value = data.agents ?? []
      parent.value = data.parent ?? null
      if (!agents.value.some(agent => agent.child_chat_id === panelId.value)) panelId.value = null
      retry.succeeded()
    } catch (error) {
      if (request === version && (!axios.isAxiosError(error) || error.response?.status !== 404)) retry.failed()
    }
  }

  function subscribe() {
    if (subscriptions.length) return
    function related(data: { chat_id: number; requester_id?: number; parent_chat_id?: number }) {
      if (data.chat_id === id.value || data.requester_id === id.value || data.parent_chat_id === id.value
        || parent.value?.id === data.chat_id || agents.value.some(a => a.child_chat_id === data.chat_id)) void load()
    }
    subscriptions.push(on('chat_agents_changed', related), on('chat_updated', related),
      on('chat_deleted', related), on('websocket_reconnected', load, { optional: true }))
    void load()
  }

  function unsubscribe() {
    version++
    retry.stop()
    subscriptions.splice(0).forEach(off => off())
  }
  onMounted(subscribe)
  onActivated(subscribe)
  onDeactivated(unsubscribe)
  onUnmounted(unsubscribe)
  watch(id, () => {
    version++
    retry.stop()
    agents.value = []
    parent.value = null
    panelId.value = null
    stopping.value.clear()
    void load()
  })

  async function stop(agent: ChatAgent) {
    const chatId = id.value
    const task = agent.task_id
    if (!chatId || agent.requester_id !== chatId || agent.finished_at || stopping.value.has(task)) return
    stopping.value.add(task)
    try {
      await axios.post(`/api/chats/${chatId}/agents/${task}/stop`)
    } catch (error) {
      reportActionError("Couldn't stop the agent.", error)
    } finally {
      stopping.value.delete(task)
      if (chatId === id.value) void load()
    }
  }
  return { agents, parent, panelId, stopping, stop }
}
