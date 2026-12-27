/**
 * API Configuration for Stimma
 *
 * In development: Uses relative /api paths (Vite proxy handles it)
 * In the native shell: Uses dynamic port from sidecar
 */
import axios from 'axios'
import { waitForMobileTransport } from './composables/useMobileRecovery.js'
import { desktop, isDesktop } from './desktop'
import { getStartupWaitMessage, waitForBackendHealth } from './utils/backendStartup'

let apiBaseUrl = '/api'
let mediaApiBaseUrl = '/api'
let wsBaseUrl = '/ws'
let backendOrigin = '' // Empty for dev (relative URLs), 'http://127.0.0.1:PORT' for the native shell
let mediaOrigin = '' // Optional dedicated bulk-media origin (separate HTTP/1.1 pool in Electron)
let initialized = false
let initPromise = null
let updateStartupStatus = null
// True when startup gave up on the health check because the active device is
// unreachable. The app still mounts; ConnectionScreen owns the window.
let startedUnreachable = false

const SESSION_HEADER = 'X-Stimma-Session-Id'

// Session id ownership: a plain UUID minted at app start and rotated after
// 30 minutes of inactivity. Sent as X-Stimma-Session-Id on every sidecar
// request; the backend stamps it onto telemetry batches.
const SESSION_IDLE_ROTATE_MS = 30 * 60 * 1000

function newSessionId() {
  try {
    return crypto.randomUUID()
  } catch {
    // Fallback for environments without crypto.randomUUID
    return `${Date.now().toString(16)}-${Math.random().toString(16).slice(2)}`
  }
}

let sessionId = newSessionId()
let lastActivityAt = Date.now()

function isSidecarUrl(url) {
  if (typeof url !== 'string') return false
  if (url.startsWith('/')) return true
  if (backendOrigin && url.startsWith(backendOrigin)) return true
  if (mediaOrigin && url.startsWith(mediaOrigin)) return true
  return false
}

function isBackendRequest(url) {
  try {
    const target = new URL(url, window.location.href)
    const knownOrigin = target.origin === (backendOrigin || window.location.origin)
      || (Boolean(mediaOrigin) && target.origin === mediaOrigin)
    return knownOrigin && (target.pathname === '/api' || target.pathname.startsWith('/api/'))
  } catch { return false }
}

function currentSessionId() {
  const now = Date.now()
  if (now - lastActivityAt > SESSION_IDLE_ROTATE_MS) {
    sessionId = newSessionId()
  }
  lastActivityAt = now
  return sessionId
}

/**
 * The current app session id (rotated on app start + 30 min inactivity).
 */
export function getSessionId() {
  return currentSessionId()
}

function installSessionHeaderInterceptors() {
  // Axios — covers all axios.* call sites across the app.
  axios.interceptors.request.use(async (config) => {
    const url = config.url || ''
    const isAbsolute = /^https?:/i.test(url)
    const fullUrl = isAbsolute ? url : `${config.baseURL || ''}${url}`
    if (isSidecarUrl(fullUrl)) {
      if (isBackendRequest(fullUrl)) await waitForMobileTransport(config.signal, config.method)
      const sid = currentSessionId()
      if (sid) {
        config.headers = config.headers || {}
        if (!config.headers[SESSION_HEADER]) {
          config.headers[SESSION_HEADER] = sid
        }
      }
    }
    return config
  })

  // window.fetch — covers all `fetch('/api/...')` call sites. Wrap once.
  if (typeof window === 'undefined' || !window.fetch) return
  if (window.__stimmaFetchSessionPatched) return
  window.__stimmaFetchSessionPatched = true
  const originalFetch = window.fetch.bind(window)
  window.fetch = async (input, init = {}) => {
    const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input?.url
    if (isSidecarUrl(url)) {
      if (isBackendRequest(url)) await waitForMobileTransport(init.signal ?? input?.signal, init.method ?? input?.method)
      const sid = currentSessionId()
      if (sid) {
        const headers = new Headers(
          init.headers || (typeof input !== 'string' ? input?.headers : undefined),
        )
        if (!headers.has(SESSION_HEADER)) {
          headers.set(SESSION_HEADER, sid)
          init = { ...init, headers }
        }
      }
    }
    return originalFetch(input, init)
  }
}

installSessionHeaderInterceptors()

/**
 * Set a callback to receive startup status updates
 */
export function setStartupStatusCallback(callback) {
  updateStartupStatus = callback
}

export { isDesktop }

/**
 * Initialize the API configuration.
 * Must be called before any API requests in the native shell.
 */
export async function initApiConfig() {
  if (initialized) return
  if (initPromise) return initPromise

  initPromise = (async () => {
    if (isDesktop()) {
      console.log('[apiConfig] Desktop shell detected, getting port...')

      // Step 1: Get the port from the native shell (retry up to 30 seconds)
      const maxAttempts = 60
      const delayMs = 500
      let port = null

      for (let attempt = 1; attempt <= maxAttempts; attempt++) {
        try {
          port = await desktop.getBackendPort()
          console.log('[apiConfig] Got port:', port)
          break
        } catch (error) {
          console.log('[apiConfig] Waiting for port, attempt', attempt, error)
          if (attempt >= maxAttempts) {
            throw new Error('Please try restarting the app')
          }
          await new Promise(resolve => setTimeout(resolve, delayMs))
        }
      }

      // Phone shells serve API/media beside the document. In dev mode that
      // document is on the computer's Vite origin, not the phone's loopback.
      const mobile = desktop.kind === 'ios' || desktop.kind === 'android'
      backendOrigin = mobile ? window.location.origin : `http://127.0.0.1:${port}`
      mediaOrigin = backendOrigin
      apiBaseUrl = `${backendOrigin}/api`
      mediaApiBaseUrl = apiBaseUrl
      wsBaseUrl = `${backendOrigin.replace(/^http/, 'ws')}/ws`
      axios.defaults.baseURL = backendOrigin

      // Step 2: Wait for backend to be ready (health check). Once the native
      // supervisor has supplied a port, there is deliberately no fixed
      // readiness deadline: a large one-time migration can legitimately take
      // several minutes and remains transactional until startup completes.
      // A remote active device that is down would otherwise keep us here
      // forever, showing a bare logo and eventually a migration message that
      // has nothing to do with what is wrong.
      let connectionState = 'connecting'
      let activeDeviceId = 'local'
      if (isDesktop()) {
        try {
          const mdState = await desktop.mdGetState()
          connectionState = mdState.connectionState
          activeDeviceId = mdState.activeDeviceId
          desktop.mdOnConnectionState((next) => { connectionState = next })
        } catch {
          // Shell without multi-device support; behave exactly as before.
        }
      }

      console.log('[apiConfig] Health checking', backendOrigin)
      const response = await waitForBackendHealth(backendOrigin, {
        retryDelayMs: delayMs,
        shouldAbort: () => connectionState === 'unreachable',
        onWaiting: ({ attempt, elapsedMs }) => {
          if (attempt === 1 || attempt % 20 === 0) {
            console.log(
              '[apiConfig] Backend is still initializing',
              Math.round(elapsedMs / 1000),
              'seconds elapsed',
            )
          }
          // The long-wait message explains a local migration. Waiting on a
          // remote device is a different story (it is being probed, or is
          // down), so say nothing rather than something untrue.
          if (activeDeviceId !== 'local') return
          const message = getStartupWaitMessage(elapsedMs)
          if (message) updateStartupStatus?.(message)
        },
      })
      if (response === null) {
        console.log('[apiConfig] Active device unreachable; mounting anyway')
        startedUnreachable = true
      } else {
        // When the Electron proxy advertises a dedicated loopback media port,
        // route bulk media there so video streams and thumbnails get their own
        // 6-connection HTTP/1.1 pool and never stall interactive API calls.
        const advertisedMedia = !mobile ? response.headers?.get?.('x-stimma-media-origin')?.trim() : null
        if (advertisedMedia && /^http:\/\/127\.0\.0\.1:\d+$/.test(advertisedMedia)) {
          mediaOrigin = advertisedMedia
          mediaApiBaseUrl = `${mediaOrigin}/api`
        }
        const message = `[apiConfig] Health check response: ${response.status}`
        console.log(message)
        // consoleBridge only forwards warn/error (A7 privacy), so send this
        // non-sensitive startup readiness status explicitly to the native log.
        if (isDesktop() && typeof desktop.log === 'function') {
          try {
            void Promise.resolve(desktop.log('info', message)).catch(() => {})
          } catch {
            // Logging must never block app startup.
          }
        }
      }
      initialized = true
      return
    } else {
      // Development mode - use relative paths (Vite proxy handles routing)
      console.log('[apiConfig] Dev mode: using relative /api paths')
    }
    initialized = true
  })()

  return initPromise
}

/**
 * Get the API base URL.
 * In dev mode: '/api'
 * In Tauri mode: 'http://127.0.0.1:PORT/api'
 */
export function getApiBase() {
  return apiBaseUrl
}

/**
 * Get the bulk media API base URL.
 * In Electron, points at the proxy's secondary loopback port so media transfers
 * (videos, MSE segments, thumbnails, variants) have their own HTTP/1.1 socket
 * pool separate from interactive JSON API calls. Everywhere else, equals getApiBase().
 */
export function getMediaApiBase() {
  return mediaApiBaseUrl
}

/**
 * Get the WebSocket base URL.
 * In dev mode: '/ws'
 * In Tauri mode: 'ws://127.0.0.1:PORT/ws'
 */
export function getWsBase() {
  return wsBaseUrl
}

/**
 * Check if API config has been initialized
 */
export function isInitialized() {
  return initialized
}

/**
 * True when startup completed without a reachable backend. Callers should
 * skip backend-dependent bootstrap work; the connection UI takes the window.
 */
export function startedWithUnreachableDevice() {
  return startedUnreachable
}

/**
 * Get the backend origin.
 * In dev mode: '' (empty, use relative URLs)
 * In Tauri mode: 'http://127.0.0.1:PORT'
 */
export function getBackendOrigin() {
  return backendOrigin
}

/**
 * Rewrite a URL for the current environment.
 * In dev mode: returns URL unchanged
 * In Tauri mode: prepends the backend origin to relative /api URLs
 */
export function rewriteUrl(url) {
  if (!backendOrigin) return url
  if (typeof url !== 'string') return url
  if (url.startsWith('/api') || url.startsWith('/ws')) {
    return backendOrigin + url
  }
  return url
}
