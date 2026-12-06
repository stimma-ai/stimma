/**
 * Profile management composable.
 *
 * Manages the current profile state and provides an API fetch wrapper
 * that automatically includes the profile header.
 */
import { ref, readonly, computed } from 'vue'
import axios from 'axios'
import { rewriteUrl, isDesktop } from '../apiConfig'
import { desktop } from '../desktop'
import { getCachedPin, syncPinTimeouts, syncNativePrivacyProtection } from './usePinLock'
import { configureSettingsAccess, readProfiles } from './useBootstrapSnapshot'
import { getSavedRouteForProfile } from './useRouteRestore'
import { syncBrowserMediaCacheProfileStates } from '../utils/mediaCache'

// Global reactive state (shared across all components)
const currentProfileId = ref(localStorage.getItem('profileId') || null)

// In the desktop app each window is pinned to one profile (browser-style
// multi-window). The pinned profile comes from the Rust window registry and
// overrides the localStorage seed above, which only decides the profile for
// the bootstrap window of a fresh install (and for plain web dev).
let windowProfileInitPromise = null

/**
 * Resolve this window's pinned profile from the Rust window registry.
 * Must be awaited before profile-scoped startup work.
 */
export function initWindowProfile() {
  if (!windowProfileInitPromise) {
    windowProfileInitPromise = (async () => {
      if (!isDesktop()) return null
      try {
        const profileId = await desktop.getWindowProfile()
        if (profileId) {
          currentProfileId.value = profileId
        }
        return profileId || null
      } catch (error) {
        console.warn('[Profile] Failed to resolve window profile:', error)
        return null
      }
    })()
  }
  return windowProfileInitPromise
}

/**
 * Record which profile this window ended up on, so the window registry can
 * restore it on relaunch and focus it on profile switches.
 */
export async function reportWindowProfile(profileId) {
  if (!isDesktop() || !profileId) return
  try {
    await desktop.reportWindowProfile(profileId)
  } catch (error) {
    console.warn('[Profile] Failed to report window profile:', error)
  }
}

/**
 * Browser-style profile switch: open (or focus) the profile's own window.
 * Returns false outside the desktop app or on failure — callers fall back
 * to the legacy in-place switch.
 */
export async function openProfileWindow(profileId) {
  if (!isDesktop() || !profileId) return false
  try {
    await desktop.openProfileWindow(profileId)
    return true
  } catch (error) {
    console.warn('[Profile] Failed to open profile window:', error)
    return false
  }
}
const profiles = ref([])
const isLoadingProfiles = ref(false)

// Protected settings are read for the current profile only (requests carry
// its headers), and a stored copy is served only while its PIN is unexpired.
// getCachedPin() applies the idle deadline synchronously, locking (and
// discarding protected snapshots) if it passed while timers were suspended.
configureSettingsAccess(profileId => {
  if (profileId !== currentProfileId.value) {
    throw new Error('Settings can only be read for the current profile')
  }
  const pin = getCachedPin(profileId)
  const requiresPin = profiles.value.find(p => p.id === profileId)?.has_pin === true
  return !requiresPin || pin !== null
})

// Computed db_guid for current profile (used in URLs and localStorage keys)
const currentDbGuid = computed(() => {
  const profile = profiles.value.find(p => p.id === currentProfileId.value)
  return profile?.db_guid || null
})

/**
 * Get the current profile ID.
 */
export function getCurrentProfileId() {
  return currentProfileId.value
}

/**
 * Get the current database GUID.
 * Used for constructing globally unique URLs and localStorage keys.
 */
export function getCurrentDbGuid() {
  return currentDbGuid.value
}

/**
 * Get the current profile's persisted deletion_epoch from profile bootstrap.
 */
export function getCurrentDeletionEpoch() {
  const profile = profiles.value.find(p => p.id === currentProfileId.value)
  return typeof profile?.deletion_epoch === 'number' ? profile.deletion_epoch : null
}

// Runs between the ID changing and 'profile-changed', ahead of every listener:
// the workspace detaches here, so no listener reads the old profile's documents.
// (Listener order on window is registration order, whatever the phase.)
let profileSwitchHook = null
export function setProfileSwitchHook(hook) {
  profileSwitchHook = hook
}

/**
 * Synchronous fail-closed check: true when the current profile requires a PIN
 * that is not cached, or when its PIN requirement is not yet verified from a
 * valid roster.
 */
export function isCurrentProfileLocked() {
  const profileId = currentProfileId.value
  if (!profileId) return true
  const profile = profiles.value.find(p => p.id === profileId)
  if (!profile || typeof profile.has_pin !== 'boolean') return true
  return profile.has_pin && getCachedPin(profileId) === null
}

function navigateToProfileRoute(targetRoute) {
  const currentUrl = new URL(window.location.href)
  const targetUrl = new URL(targetRoute, currentUrl)
  const sameDocument =
    targetUrl.origin === currentUrl.origin &&
    targetUrl.pathname === currentUrl.pathname &&
    targetUrl.search === currentUrl.search
  if (sameDocument) {
    if (targetUrl.href !== currentUrl.href) {
      window.history.replaceState(window.history.state, '', targetUrl.href)
    }
    window.location.reload()
  } else {
    window.location.href = targetRoute
  }
}

/**
 * Set the current profile ID.
 * Updates localStorage and triggers data refresh.
 */
export function setCurrentProfileId(profileId, { report = true } = {}) {
  const oldProfileId = currentProfileId.value
  if (oldProfileId === profileId) return // No change

  // Dispatch 'profile-will-change' BEFORE changing the profile ID
  // This allows composables to flush pending saves to the OLD profile's storage
  window.dispatchEvent(new CustomEvent('profile-will-change', {
    detail: { oldProfileId, newProfileId: profileId }
  }))

  // Now update the profile ID
  currentProfileId.value = profileId
  localStorage.setItem('profileId', profileId)
  if (report) void reportWindowProfile(profileId)
  profileSwitchHook?.()

  // Dispatch 'profile-changed' AFTER changing the profile ID
  // This triggers composables to reload from the NEW profile's storage
  window.dispatchEvent(new CustomEvent('profile-changed', { detail: { profileId } }))
}

async function clearDesktopDragCache() {
  if (!isDesktop() || typeof desktop?.clearDragCache !== 'function') return
  try {
    await desktop.clearDragCache()
  } catch {
    // Best-effort cleanup
  }
}

let profileReloading = false

/**
 * True once reloadToProfile() has started navigating this window to another
 * profile; outgoing views must not consume the target profile's recovery state.
 */
export function isProfileReloading() {
  return profileReloading
}

/**
 * Switch this window to `profileId` and reload onto its saved route so no
 * profile-scoped views, `<KeepAlive>` caches, or module singletons survive.
 * Startup shows the lock screen if the target profile requires a PIN and none
 * is cached.
 */
export async function reloadToProfile(profileId) {
  profileReloading = true
  try {
    const targetRoute = getSavedRouteForProfile(profileId)
    setCurrentProfileId(profileId, { report: false })
    await reportWindowProfile(profileId)
    await clearDesktopDragCache()
    navigateToProfileRoute(targetRoute)
  } catch (error) {
    profileReloading = false
    throw error
  }
}

/**
 * Fetch wrapper that automatically includes the X-Profile-ID header.
 * Use this instead of raw fetch() for all API calls.
 */
export async function apiFetch(url, options = {}) {
  const headers = { ...options.headers }
  if (currentProfileId.value) {
    headers['X-Profile-ID'] = currentProfileId.value
  }
  return fetch(url, { ...options, headers })
}

/**
 * This window's profile no longer exists — close the window (browser-style).
 * Returns false when it is the last window (or outside the desktop app); the
 * caller then falls back to another profile in place.
 */
async function closeWindowForDeletedProfile() {
  if (!isDesktop()) return false
  try {
    return await desktop.closeDeletedProfileWindow()
  } catch (error) {
    console.warn('[Profile] Failed to close window for deleted profile:', error)
    return false
  }
}

// How old a shared roster may be for callers that only need "the current
// one" during startup or a remount, rather than a confirmed re-read.
const PROFILES_REUSE_MAX_AGE_MS = 30_000

/**
 * Load available profiles from the API.
 *
 * `reuse: true` accepts the shared startup roster (or joins its request) when
 * it is recent; the default asks the server, as callers reacting to a change
 * need. Either way the result goes through the same validation below.
 */
export async function loadProfiles({ reuse = false, throwOnError = false, reloadOnFallback = false } = {}) {
  isLoadingProfiles.value = true
  try {
    const data = await readProfiles(reuse ? { maxAgeMs: PROFILES_REUSE_MAX_AGE_MS } : { fresh: true })
    const currentId = currentProfileId.value
    // Whether this window was showing the current profile, rather than starting up.
    const previousPinById = new Map(
      profiles.value.map(p => [p.id, Boolean(p?.has_pin)]),
    )
    const wasListed = !!currentId && profiles.value.some(p => p.id === currentId)
    profiles.value = data.profiles
    syncPinTimeouts(profiles.value)
    const pinStates = profiles.value
      .filter(p => p && typeof p.db_guid === 'string' && p.db_guid && typeof p.has_pin === 'boolean')
      .map(p => ({ dbGuid: p.db_guid, hasPin: p.has_pin }))
    const newlyProtected = profiles.value.some(
      p => p && p.has_pin === true && previousPinById.get(p.id) === false,
    )
    if (pinStates.length > 0) {
      if (isDesktop()) {
        if (typeof desktop?.syncMediaCacheProfileStates === 'function') {
          void Promise.resolve(desktop.syncMediaCacheProfileStates(pinStates)).catch(() => {})
        }
        if (newlyProtected) {
          void clearDesktopDragCache()
        }
      } else {
        void syncBrowserMediaCacheProfileStates(pinStates).catch(() => {})
      }
    }

    // If current profile ID is null or doesn't match any loaded profile,
    // set it to the first profile's ID
    const exists = profiles.value.some(p => p.id === currentId)
    // A pinned profile that vanished means it was deleted: this window
    // closes rather than silently becoming another profile's window. The
    // last window can't close, so it falls through to the fallback below.
    if (currentId && !exists && profiles.value.length > 0) {
      if (await closeWindowForDeletedProfile()) return
    }
    if ((!currentId || !exists) && profiles.value.length > 0) {
      const fallback = profiles.value[0].id
      currentProfileId.value = fallback
      localStorage.setItem('profileId', fallback)
      if (wasListed || (reloadOnFallback && currentId)) {
        // Everything on screen, and the workspace it reads, belongs to the
        // deleted profile: start over on the fallback's own last route.
        await reportWindowProfile(fallback)
        await clearDesktopDragCache()
        navigateToProfileRoute(getSavedRouteForProfile(fallback))
      } else {
        syncNativePrivacyProtection()
        void reportWindowProfile(fallback)
      }
    }
  } catch (error) {
    console.error('Failed to load profiles:', error)
    if (throwOnError) throw error
  } finally {
    isLoadingProfiles.value = false
  }
}

/**
 * Ensure a valid current profile is selected before profile-scoped UI mounts.
 */
export async function initializeCurrentProfile() {
  await loadProfiles()
  return currentProfileId.value
}

// Listen for profiles-changed browser event (dispatched by useWebSocket).
// The fresh read below replaces the shared roster for everyone.
window.addEventListener('profiles-changed', async () => {
  console.log('[Profile] Received profiles-changed, reloading profiles')
  await loadProfiles({ reloadOnFallback: true })
})

/**
 * Composable hook for profile management.
 */
export function useProfile() {
  return {
    // State (readonly to prevent accidental mutation)
    currentProfileId: readonly(currentProfileId),
    currentDbGuid: readonly(currentDbGuid),
    profiles: readonly(profiles),
    isLoadingProfiles: readonly(isLoadingProfiles),

    // Actions
    setCurrentProfileId,
    loadProfiles,
    initializeCurrentProfile,

    // API helper
    apiFetch,

    // Computed helpers
    getCurrentProfile: () => profiles.value.find(p => p.id === currentProfileId.value),
    getCurrentDbGuid,
  }
}

// Install a global fetch interceptor.
// This automatically adds profile/PIN headers and rewrites URLs for Tauri mode.
const originalFetch = window.fetch
window.fetch = async function(url, options = {}) {
  // Only intercept API calls - check both relative and absolute URLs
  if (typeof url === 'string' && (url.startsWith('/api') || url.includes('/api/'))) {
    // Rewrite URL for Tauri mode (adds backend origin to relative URLs)
    const rewrittenUrl = rewriteUrl(url)
    const headers = { ...options.headers }
    if (currentProfileId.value) {
      headers['X-Profile-ID'] = currentProfileId.value
    }
    // Add PIN header if we have a cached PIN for this profile
    const cachedPin = getCachedPin(currentProfileId.value)
    if (cachedPin) {
      headers['X-Profile-PIN'] = cachedPin
    }
    return originalFetch(rewrittenUrl, { ...options, headers })
  }
  return originalFetch(url, options)
}

// Install axios interceptor for profile/PIN headers.
axios.interceptors.request.use(async (config) => {
  // Add profile header to all API requests
  // In Tauri mode, URLs are absolute like http://127.0.0.1:PORT/api/...
  config.headers = config.headers || {}
  // A request made on behalf of one profile can finish being prepared after the
  // window has switched to another (see workspaceStore's flush).
  const profileId = config.profileId ?? currentProfileId.value
  if (profileId) {
    config.headers['X-Profile-ID'] = profileId
  } else {
    delete config.headers['X-Profile-ID']
  }
  // Add PIN header if we have a cached PIN for this profile
  const cachedPin = getCachedPin(profileId)
  if (cachedPin) {
    config.headers['X-Profile-PIN'] = cachedPin
  }
  return config
})
