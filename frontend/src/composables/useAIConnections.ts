/**
 * Plan connections (Claude, ChatGPT, Antigravity): status, sign-in sessions,
 * sign-out. One module-level store, so the connections list, a connection's
 * page and the setup wizard all see the same state, and a sign-in started on a
 * page keeps going when the person steps back to the list.
 *
 * The HTTP contract is documented in backend/ai_connections/base.py.
 */
import { reactive } from 'vue'
import axios from 'axios'
import { getApiBase } from '../apiConfig'
import { isDesktop } from '../desktop'

export type PlanKind = 'claude' | 'chatgpt' | 'antigravity'
export const PLAN_KINDS: PlanKind[] = ['claude', 'chatgpt', 'antigravity']

export interface PlanProgram {
  name: string
  source: 'own' | 'desktop' | 'managed' | null
  version: string | null
  update_available?: boolean
}

export interface PlanLimit {
  resets_at: string | null
  window: string | null
}

export interface PlanStatus {
  kind: PlanKind
  state: 'connected' | 'signed_out' | 'not_installed' | 'error'
  program: PlanProgram | null
  account: string | null
  plan: string | null
  limit: PlanLimit | null
  error: string | null
  /** The plan's own usage page, where it has one (ChatGPT). */
  manage_usage_url?: string | null
}

export type SessionPhase = 'installing' | 'signing_in' | 'waiting_for_input' | 'done' | 'error' | 'cancelled'

export interface SignInSession {
  kind: PlanKind
  id: string
  phase: SessionPhase
  progress: number | null
  message: string | null
  auth_url: string | null
  input: { kind: 'code' | 'url'; prompt: string } | null
  terminal: boolean
  error: { code: string; message: string } | null
}

const FINISHED: SessionPhase[] = ['done', 'error', 'cancelled']
const POLL_MS = 1000

const store = reactive({
  loaded: false,
  loading: false,
  headless: false,
  connections: {} as Partial<Record<PlanKind, PlanStatus>>,
  sessions: {} as Partial<Record<PlanKind, SignInSession>>,
})

const pollTimers: Partial<Record<PlanKind, ReturnType<typeof setTimeout>>> = {}
// Sessions whose sign-in page was opened automatically, so a poll never opens one twice.
const openedAuthUrls = new Set<string>()
// Sign-in pages the person has opened. In a browser tab, a page can only be
// opened from a click (popup blockers), so the UI offers a button until then.
const openedPages = reactive(new Set<string>())

function base() {
  return `${getApiBase()}/ai/connections`
}

export function errorMessage(error: any, fallback: string): string {
  const detail = error?.response?.data?.detail
  if (typeof detail === 'string' && detail) return detail
  if (detail?.message) return detail.message
  return fallback
}

// Refreshes overlap (a finished sign-in and the list coming back both ask);
// only the newest answer is applied, so an older one can't undo a connection.
let refreshSeq = 0

async function refresh() {
  const seq = ++refreshSeq
  store.loading = true
  try {
    const { data } = await axios.get(`${base()}/`)
    if (seq !== refreshSeq) return
    store.headless = Boolean(data?.headless)
    store.connections = data?.connections || {}
    store.loaded = true
  } catch {
    // Plan connections are optional; the rest of the list still works.
    if (seq === refreshSeq) store.loaded = true
  } finally {
    if (seq === refreshSeq) store.loading = false
  }
}

function isConnected(kind: PlanKind) {
  return store.connections[kind]?.state === 'connected'
}

function anyConnected() {
  return PLAN_KINDS.some(isConnected)
}

/** True once the person has the sign-in page open (always true in the desktop app, which opens it itself). */
export function signInPageOpened(url: string | null | undefined) {
  return !url || openedPages.has(url)
}

/** Opens a sign-in page in the system browser (desktop) or a new tab. */
export async function openSignInPage(url: string) {
  openedPages.add(url)
  try {
    const { desktop } = await import('../desktop')
    await desktop.openAuthUrl(url)
  } catch {
    window.open(url, '_blank', 'noopener,noreferrer')
  }
}

/** The plan's own usage page, once its status is known; null otherwise. */
export function manageUsageUrl(kind: PlanKind): string | null {
  return store.connections[kind]?.manage_usage_url || null
}

/** Opens the plan's own usage page in the system browser (desktop) or a new tab. */
export async function openManageUsage(kind: PlanKind) {
  const url = manageUsageUrl(kind)
  if (!url) return
  const { desktop } = await import('../desktop')
  await desktop.openExternal(url)
}

function stopPolling(kind: PlanKind) {
  const timer = pollTimers[kind]
  if (timer) clearTimeout(timer)
  delete pollTimers[kind]
}

function applySession(session: SignInSession) {
  store.sessions[session.kind] = session
  // The server never opens a browser; the page opens the sign-in page here,
  // once per attempt, on whichever device the person is using.
  if (session.auth_url && !openedAuthUrls.has(session.id) && isDesktop()) {
    openedAuthUrls.add(session.id)
    void openSignInPage(session.auth_url)
  }
  if (FINISHED.includes(session.phase)) {
    stopPolling(session.kind)
    if (session.phase === 'done') void refresh()
  } else {
    schedulePoll(session.kind)
  }
}

function schedulePoll(kind: PlanKind) {
  stopPolling(kind)
  pollTimers[kind] = setTimeout(async () => {
    delete pollTimers[kind]
    const current = store.sessions[kind]
    if (!current || FINISHED.includes(current.phase)) return
    try {
      const { data } = await axios.get(`${base()}/sessions/${encodeURIComponent(current.id)}`)
      // A newer attempt replaced this one while the request was out.
      if (store.sessions[kind]?.id !== current.id) return
      applySession(data)
    } catch (error: any) {
      if (store.sessions[kind]?.id !== current.id) return
      if (error?.response?.status === 404) {
        store.sessions[kind] = { ...current, phase: 'error', error: { code: 'session_lost', message: 'Sign-in stopped. Try again.' } }
        return
      }
      schedulePoll(kind) // transient; keep asking
    }
  }, POLL_MS)
}

async function connect(kind: PlanKind) {
  stopPolling(kind)
  const { data } = await axios.post(`${base()}/${kind}/connect`)
  applySession(data)
  return data as SignInSession
}

async function submitInput(kind: PlanKind, text: string) {
  const session = store.sessions[kind]
  if (!session) return
  const { data } = await axios.post(`${base()}/sessions/${encodeURIComponent(session.id)}/input`, { text })
  applySession(data)
}

async function cancel(kind: PlanKind) {
  const session = store.sessions[kind]
  stopPolling(kind)
  delete store.sessions[kind]
  if (!session || FINISHED.includes(session.phase)) return
  try {
    await axios.post(`${base()}/sessions/${encodeURIComponent(session.id)}/cancel`)
  } catch {
    // The session ends on its own; nothing to recover.
  }
}

/** Forget a finished session so its page shows the plain state again. */
function clearSession(kind: PlanKind) {
  const session = store.sessions[kind]
  if (session && FINISHED.includes(session.phase)) delete store.sessions[kind]
}

async function signOut(kind: PlanKind) {
  const { data } = await axios.post(`${base()}/${kind}/sign-out`)
  if (data?.kind) store.connections[kind] = data
  else await refresh()
}

/** The terminal socket for a headless sign-in that runs the vendor's own program. */
export function terminalSocketUrl(sessionId: string) {
  const path = `${getApiBase()}/ai/connections/sessions/${encodeURIComponent(sessionId)}/terminal`
  if (path.startsWith('/')) {
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
    return `${protocol}//${window.location.host}${path}`
  }
  return path.replace(/^http/, 'ws')
}

export function useAIConnections() {
  if (!store.loaded && !store.loading) void refresh()
  return { store, refresh, isConnected, anyConnected, connect, submitInput, cancel, clearSession, signOut }
}
