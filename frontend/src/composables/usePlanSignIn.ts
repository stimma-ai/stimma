/**
 * Signing in to one plan (Claude, ChatGPT, Antigravity): its status, the
 * sign-in session in progress, and the actions on it. Settings' connection
 * pages and the setup flow both drive a plan through this, over the shared
 * store in useAIConnections.
 */
import { computed, ref } from 'vue'
import { useAIConnections, errorMessage, type PlanKind } from './useAIConnections'
import { PLAN_VENDORS } from '../components/settings/connections/planVendors'

const ENDED = ['done', 'error', 'cancelled']

export function usePlanSignIn(kind: () => PlanKind) {
  const connections = useAIConnections()
  const { store } = connections

  const status = computed(() => store.connections[kind()])
  const connected = computed(() => status.value?.state === 'connected')
  const session = computed(() => store.sessions[kind()])
  const active = computed(() => !!session.value && !ENDED.includes(session.value.phase))
  const busy = ref(false)
  const actionError = ref('')

  /** ChatGPT refuses plans other than Plus and Pro. */
  const planRefused = computed(() => {
    const code = session.value?.phase === 'error' ? session.value.error?.code || '' : ''
    return /plan/i.test(code)
  })
  const sessionError = computed(() => (
    session.value?.phase === 'error' && !planRefused.value ? session.value.error?.message || 'Sign-in failed.' : ''
  ))
  const statusError = computed(() => status.value?.state === 'error' ? status.value.error || '' : '')
  const error = computed(() => actionError.value || sessionError.value || statusError.value)

  async function start() {
    if (busy.value) return
    busy.value = true
    actionError.value = ''
    connections.clearSession(kind())
    try {
      await connections.connect(kind())
    } catch (err) {
      actionError.value = errorMessage(err, `Could not connect ${PLAN_VENDORS[kind()].name}.`)
    } finally {
      busy.value = false
    }
  }

  /** A code (Antigravity) or the address the browser landed on (ChatGPT, headless). */
  async function submit(text: string) {
    actionError.value = ''
    try {
      await connections.submitInput(kind(), text)
    } catch (err) {
      actionError.value = errorMessage(err, kind() === 'chatgpt' ? 'That address did not work.' : 'That code did not work.')
    }
  }

  function cancel() {
    actionError.value = ''
    return connections.cancel(kind())
  }

  /** True when signed out. */
  async function signOut() {
    busy.value = true
    actionError.value = ''
    try {
      await connections.signOut(kind())
      return true
    } catch (err) {
      actionError.value = errorMessage(err, 'Could not sign out.')
      return false
    } finally {
      busy.value = false
    }
  }

  function clearSession() {
    connections.clearSession(kind())
  }

  return { store, status, connected, session, active, busy, actionError, planRefused, error, start, submit, cancel, signOut, clearSession }
}
