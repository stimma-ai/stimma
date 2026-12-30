import { computed, onActivated, onDeactivated, onMounted, onUnmounted, reactive, watch, type Ref } from 'vue'
import type { BackgroundTask } from '../components/chat/BackgroundTasksBar.vue'
import { createLoadRetry } from '../utils/loadRetry.js'
import { withReadDeadline } from '../utils/readDeadline'
import { useAgentActivity } from './useAgentActivity'
import { reportActionError } from './useToasts'
import { useWebSocket } from './useWebSocket'

/** Work in the composer. Task ids are local to a chat and can repeat across profiles. */
export function useChatBackgroundTasks(chatId: Ref<number | null>, scope: () => string) {
  const { on } = useWebSocket()
  const { resyncAgentActivity } = useAgentActivity()
  const tasks = reactive(new Map<string, BackgroundTask>())
  const sending = reactive(new Set<string>())
  const running = computed(() => Array.from(tasks.values(), task => ({
    ...task, stopPending: sending.has(task.id),
  })))
  const subscriptions: Array<() => void> = []
  const retry = createLoadRetry(load)
  let generation = 0
  // Updates received during a read win over that snapshot, task by task.
  let changed: Set<string> | null = null

  function update(id: string, task?: BackgroundTask) {
    changed?.add(id)
    if (task?.state === 'running') {
      const alreadyStopping = tasks.get(id)?.stopping
      if (alreadyStopping || task.stopping) {
        tasks.set(id, { ...task, stopping: true })
        if (!alreadyStopping && !changed) retry.failed()
      } else tasks.set(id, task)
    } else {
      tasks.delete(id)
    }
  }

  async function load() {
    const id = chatId.value
    if (!id || !subscriptions.length) return
    const changes = new Set<string>()
    changed = changes
    try {
      const fresh: BackgroundTask[] = await withReadDeadline(async signal => {
        const response = await fetch(`/api/chats/${id}/background`, { signal })
        if (!response.ok) throw new Error(await response.text())
        const { tasks } = await response.json()
        if (!Array.isArray(tasks)) throw new Error('Missing background tasks')
        return tasks
      })
      if (changed !== changes) return
      const previous = new Set(tasks.keys())
      // Keep both the server's list and any tasks updated while it was in flight.
      const present = new Set(changes)
      for (const task of fresh) {
        present.add(task.id)
        if (!changes.has(task.id)) update(task.id, task)
      }
      for (const key of previous) {
        if (!present.has(key)) tasks.delete(key)
      }
      if ([...previous].some(key => !tasks.has(key))) void resyncAgentActivity()
      // Only follow up when a stop was accepted but cleanup is still running.
      // A dropped completion event must not leave a spinner forever.
      if (running.value.some(t => t.stopping)) retry.failed()
      else retry.succeeded()
    } catch {
      if (changed === changes) retry.failed()
    } finally {
      if (changed === changes) changed = null
    }
  }

  async function stop(taskId: string) {
    const id = chatId.value
    if (!id || !tasks.has(taskId) || sending.has(taskId)) return
    const version = generation
    sending.add(taskId)
    try {
      const result = await withReadDeadline(async signal => {
        const response = await fetch(`/api/chats/${id}/background/${encodeURIComponent(taskId)}/cancel`, {
          method: 'POST', signal,
        })
        if (response.status === 404) return null // already gone, e.g. after a server restart
        if (!response.ok) throw new Error(await response.text())
        const task: BackgroundTask = await response.json()
        if (task?.id !== taskId || !['running', 'completed', 'failed'].includes(task.state)) {
          throw new Error('Could not confirm task status')
        }
        return task
      }, 10_000)
      if (version !== generation || !tasks.has(taskId)) return
      if (result?.state === 'running') {
        update(taskId, { ...tasks.get(taskId)!, stopping: true })
      } else {
        update(taskId)
        void resyncAgentActivity()
      }
    } catch (error) {
      if (version !== generation || !tasks.has(taskId)) return
      reportActionError("Couldn't stop it.", error)
      void load()
    } finally {
      if (version === generation) sending.delete(taskId)
    }
  }

  function subscribe() {
    if (subscriptions.length) return
    function receive(data: { chat_id: number; task: BackgroundTask }) {
      if (data.chat_id === chatId.value && data.task) update(data.task.id, data.task)
    }
    subscriptions.push(
      on('background_task_updated', receive),
      on('background_task_finished', receive),
      on('background_task_state', (data: { chat_id: number; task_id: string; state: string }) => {
        if (data.chat_id === chatId.value && data.state !== 'running') update(data.task_id)
      }),
      on('websocket_reconnected', load, { optional: true }),
    )
    void load()
  }

  function reset() {
    generation++
    changed = null
    retry.succeeded()
    tasks.clear()
    sending.clear()
  }
  function unsubscribe() {
    subscriptions.splice(0).forEach(off => off())
    reset()
  }
  onMounted(subscribe)
  onActivated(subscribe)
  onDeactivated(unsubscribe)
  onUnmounted(unsubscribe)
  watch([chatId, scope], () => {
    reset()
    void load()
  })
  return { running, stop }
}
