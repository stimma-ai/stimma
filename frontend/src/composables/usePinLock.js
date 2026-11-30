/**
 * PIN lock composable for profile protection.
 *
 * Manages PIN cache with sessionStorage persistence, idle timeout tracking, and PIN modal state.
 * PINs are cached in sessionStorage to survive page reloads within the same browser session,
 * but are cleared when the browser tab is closed.
 */
import { ref, readonly, nextTick } from 'vue'
import { getCurrentProfileId } from './useProfile'
import { getApiBase } from '../apiConfig'
import { makeGlobalKey } from '../utils/storageKeys'
import { connectionFailure, pinVerificationError } from '../utils/proxyFailure.ts'
import { invalidateSettingsSnapshots, readProfiles } from './useBootstrapSnapshot'
import {
  isMobileShell,
  setMobilePrivacyProtection,
  confirmMobilePrivacyReady,
} from '../desktop/mobileBridge.ts'

// PIN cache storage key (global, not per-profile — PIN cache spans profiles)
function getPinCacheStorageKey() {
  return makeGlobalKey('pin_cache')
}

// In-memory PIN cache:
//   profileId -> { pin: string, lastActivity: number, timeoutMinutes: number|null }
// Hydrated from sessionStorage on load. timeoutMinutes is the idle limit the
// server last reported for the profile; it lets hydration expire an entry
// without a round trip.
const pinCache = new Map()
const pinTimeouts = new Map()
const DEFAULT_TIMEOUT_MINUTES = 30

// Hydrate PIN cache from sessionStorage on module load. The persisted
// lastActivity is honored: the idle clock must survive a reload, because the
// app reloads itself on every device switch, retry, and profile switch, and
// restarting the clock on each of those meant a PIN could effectively never
// expire while working remotely.
try {
  const stored = sessionStorage.getItem(getPinCacheStorageKey())
  if (stored) {
    const data = JSON.parse(stored)
    const now = Date.now()
    for (const [profileId, entry] of Object.entries(data)) {
      if (!entry?.pin) continue
      // Old entries without a trustworthy deadline must require a fresh PIN.
      if (!Number.isFinite(entry.lastActivity) || !Number.isFinite(entry.timeoutMinutes)) continue
      const { lastActivity, timeoutMinutes } = entry
      if (now - lastActivity >= timeoutMinutes * 60 * 1000) continue
      pinCache.set(profileId, { pin: entry.pin, lastActivity, timeoutMinutes })
    }
  }
} catch (e) {
  // Ignore parse errors, start fresh
}

/**
 * Persist PIN cache to sessionStorage.
 */
function persistPinCache() {
  try {
    const data = {}
    for (const [profileId, entry] of pinCache.entries()) {
      data[profileId] = {
        pin: entry.pin,
        lastActivity: entry.lastActivity,
        timeoutMinutes: entry.timeoutMinutes ?? null,
      }
    }
    sessionStorage.setItem(getPinCacheStorageKey(), JSON.stringify(data))
  } catch (e) {
    // Ignore storage errors (e.g., quota exceeded)
  }
}

// Modal state
const showPinModal = ref(false)
const pinModalProfileId = ref(null)
const pinModalError = ref('')
const pinModalCallback = ref(null)

// Expiry is local and synchronous. Network refreshes must never hold the
// privacy boundary open, and a returning input must not revive an expired PIN.
let idleCheckInterval = null
let idleDeadlineTimer = null
let tracking = false
let nativeActive = true
let privacyEpoch = 0
let documentProtectedProfile = null
let outgoingProtectedProfile = null
let privacyProtectionEpoch = 0
let lastNativePrivacyProtection = null
let lastNativePrivacyLocked = null
let pendingNativeResumeConfirm = false
let pendingNativeResumeToken = null
const IDLE_CHECK_INTERVAL_MS = 10000
const ACTIVITY_PERSIST_INTERVAL_MS = 5000
let lastActivityPersistAt = 0

function isProfilePinProtected(id) {
  return Boolean(id && (pinTimeouts.has(id) || pinCache.has(id)))
}

function isCurrentProfilePinProtected() {
  return isProfilePinProtected(getCurrentProfileId())
}

function hasProtectedDocumentContent() {
  const id = getCurrentProfileId()
  if (isProfilePinProtected(id)) {
    documentProtectedProfile = id
    return true
  }
  return isProfilePinProtected(documentProtectedProfile) || isProfilePinProtected(outgoingProtectedProfile)
}

function hasUnlockedDocumentContent() {
  const id = getCurrentProfileId()
  return Boolean(
    (id && pinCache.has(id))
    || (documentProtectedProfile && pinCache.has(documentProtectedProfile))
    || (outgoingProtectedProfile && pinCache.has(outgoingProtectedProfile))
  )
}

function syncNativePrivacyProtection() {
  const enabled = hasProtectedDocumentContent()
  const locked = enabled && !hasUnlockedDocumentContent()
  if (!isMobileShell()) return
  const epoch = ++privacyProtectionEpoch
  if (enabled) {
    if (lastNativePrivacyProtection === true && lastNativePrivacyLocked === locked) return
    lastNativePrivacyProtection = true
    lastNativePrivacyLocked = locked
    void setMobilePrivacyProtection(true, locked)
    return
  }
  if (lastNativePrivacyProtection === false && lastNativePrivacyLocked === false) return
  // Disarm only after Vue and the browser have painted a safe frame so a
  // replacement document (or PIN removal) never drops protection early.
  void (async () => {
    await nextTick()
    await waitForRenderedFrame()
    if (epoch !== privacyProtectionEpoch || !contentVisible() || hasProtectedDocumentContent()) return
    lastNativePrivacyProtection = false
    lastNativePrivacyLocked = false
    void setMobilePrivacyProtection(false, false)
  })()
}

function waitForRenderedFrame() {
  if (typeof requestAnimationFrame !== 'function') return Promise.resolve()
  return new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve())))
}

function coverPrivateContent() {
  privacyEpoch++
  document.documentElement.setAttribute('data-pin-privacy', '')
}

function contentVisible() {
  return nativeActive && document.visibilityState !== 'hidden'
}

function interfaceActive() {
  return contentVisible() && document.hasFocus()
}

async function revealPrivateContent() {
  if (outgoingProtectedProfile) return
  const epoch = ++privacyEpoch
  const resumeToken = pendingNativeResumeToken
  // Auto-lock listeners change Vue state synchronously; wait for their DOM
  // patch before removing the cover, including teleported media and dialogs.
  await nextTick()
  if (epoch !== privacyEpoch || !contentVisible() || outgoingProtectedProfile) return
  document.documentElement.removeAttribute('data-pin-privacy')
  if (!pendingNativeResumeConfirm || !isMobileShell()) return
  await waitForRenderedFrame()
  if (epoch === privacyEpoch && contentVisible() && !outgoingProtectedProfile) {
    pendingNativeResumeConfirm = false
    pendingNativeResumeToken = null
    void confirmMobilePrivacyReady(resumeToken)
  }
}

function expirePin(profileId, cached, now = Date.now()) {
  if (now - cached.lastActivity < cached.timeoutMinutes * 60 * 1000) return false
  pinCache.delete(profileId)
  persistPinCache()
  invalidateSettingsSnapshots()
  syncNativePrivacyProtection()
  if (profileId === getCurrentProfileId()) {
    coverPrivateContent()
    window.dispatchEvent(new CustomEvent('pin-auto-locked', { detail: { profileId } }))
    void revealPrivateContent()
  } else if (profileId === outgoingProtectedProfile) {
    coverPrivateContent()
  }
  return true
}

function checkLocalTimeouts() {
  const now = Date.now()
  for (const [profileId, cached] of pinCache) expirePin(profileId, cached, now)
  scheduleIdleDeadline()
}

function scheduleIdleDeadline() {
  clearTimeout(idleDeadlineTimer)
  idleDeadlineTimer = null
  if (!tracking || !pinCache.size) return
  const deadline = Math.min(...[...pinCache.values()].map(c => c.lastActivity + c.timeoutMinutes * 60 * 1000))
  idleDeadlineTimer = setTimeout(checkLocalTimeouts, Math.max(0, deadline - Date.now()))
}

// Called whenever profile metadata loads (including timeout edits). Cache the
// policy even before a PIN is entered so unlock starts with the actual limit.
function syncPinTimeouts(profiles) {
  for (const profile of profiles) {
    if (!profile.has_pin) {
      pinTimeouts.delete(profile.id)
      pinCache.delete(profile.id)
      if (documentProtectedProfile === profile.id) documentProtectedProfile = null
      if (outgoingProtectedProfile === profile.id) outgoingProtectedProfile = null
      continue
    }
    const timeout = profile.pin_idle_timeout_minutes || DEFAULT_TIMEOUT_MINUTES
    pinTimeouts.set(profile.id, timeout)
    const cached = pinCache.get(profile.id)
    if (cached) cached.timeoutMinutes = timeout
  }
  checkLocalTimeouts()
  persistPinCache()
  syncNativePrivacyProtection()
}

function updateActivity(profileId = null) {
  const id = profileId || getCurrentProfileId()
  const cached = pinCache.get(id)
  if (!cached) return
  const now = Date.now()
  if (expirePin(id, cached, now)) {
    scheduleIdleDeadline()
    return
  }
  cached.lastActivity = now
  scheduleIdleDeadline()
  if (now - lastActivityPersistAt >= ACTIVITY_PERSIST_INTERVAL_MS) {
    lastActivityPersistAt = now
    persistPinCache()
  }
}

function handleActivity(event) {
  if (!interfaceActive()) return
  const cached = pinCache.get(getCurrentProfileId())
  if (cached && expirePin(getCurrentProfileId(), cached)) {
    // Consume the waking gesture rather than deliver it to private controls.
    event?.stopImmediatePropagation()
    if (event?.cancelable) event.preventDefault()
    scheduleIdleDeadline()
    return
  }
  updateActivity()
}

function handleInactive() {
  privacyEpoch++
  if (hasUnlockedDocumentContent()) coverPrivateContent()
  checkLocalTimeouts()
}

function handleBlur() {
  // A visible desktop window can lose focus without being backgrounded.
  // Recheck expiry, but keep an unlocked workspace visible.
  checkLocalTimeouts()
}

function handleResume() {
  checkLocalTimeouts()
  if (lastNativePrivacyProtection !== false && !hasProtectedDocumentContent()) {
    syncNativePrivacyProtection()
  }
  // Focus and visibility are lifecycle signals, not user activity.
  void revealPrivateContent()
}

function handleVisibility() {
  if (document.visibilityState === 'hidden') handleInactive()
  else handleResume()
}

function handleNativeActivity(event) {
  nativeActive = event.detail === true
  pendingNativeResumeConfirm = nativeActive
  pendingNativeResumeToken = nativeActive && typeof window.__stimmaPrivacyToken === 'number'
    ? window.__stimmaPrivacyToken
    : null
  if (nativeActive) handleResume()
  else handleInactive()
}

function handleProfileChanged() {
  const id = getCurrentProfileId()
  if (documentProtectedProfile && documentProtectedProfile !== id && pinCache.has(documentProtectedProfile)) {
    outgoingProtectedProfile = documentProtectedProfile
    coverPrivateContent()
  }
  syncNativePrivacyProtection()
}

// Fail safe right after module evaluation on reload if a PIN-protected session
// is already cached (microtask avoids circular-import TDZ with useProfile).
if (typeof window !== 'undefined' && pinCache.size > 0) {
  queueMicrotask(() => {
    if (isCurrentProfilePinProtected()) syncNativePrivacyProtection()
  })
}

const activityEvents = ['mousemove', 'scroll', 'mousedown', 'keydown', 'touchstart']
function startIdleTracking() {
  if (typeof window === 'undefined' || tracking) return
  tracking = true
  for (const type of activityEvents) window.addEventListener(type, handleActivity, true)
  window.addEventListener('blur', handleBlur)
  window.addEventListener('focus', handleResume)
  window.addEventListener('pagehide', handleInactive)
  window.addEventListener('pageshow', handleResume)
  window.addEventListener('stimma:app-active', handleNativeActivity)
  window.addEventListener('profile-changed', handleProfileChanged)
  document.addEventListener('visibilitychange', handleVisibility)
  if (isCurrentProfilePinProtected()) syncNativePrivacyProtection()
  checkLocalTimeouts()
  if (!contentVisible()) handleInactive()
  idleCheckInterval = setInterval(checkIdleTimeouts, IDLE_CHECK_INTERVAL_MS)
  void checkIdleTimeouts()
}

function stopIdleTracking() {
  if (typeof window === 'undefined') return
  tracking = false
  documentProtectedProfile = null
  outgoingProtectedProfile = null
  privacyProtectionEpoch++
  lastNativePrivacyProtection = null
  lastNativePrivacyLocked = null
  pendingNativeResumeConfirm = false
  pendingNativeResumeToken = null
  for (const type of activityEvents) window.removeEventListener(type, handleActivity, true)
  window.removeEventListener('blur', handleBlur)
  window.removeEventListener('focus', handleResume)
  window.removeEventListener('pagehide', handleInactive)
  window.removeEventListener('pageshow', handleResume)
  window.removeEventListener('stimma:app-active', handleNativeActivity)
  window.removeEventListener('profile-changed', handleProfileChanged)
  document.removeEventListener('visibilitychange', handleVisibility)
  clearInterval(idleCheckInterval)
  clearTimeout(idleDeadlineTimer)
  idleCheckInterval = idleDeadlineTimer = null
}

async function checkIdleTimeouts() {
  checkLocalTimeouts()
  for (const [profileId, cached] of pinCache) {
    const requestedTimeout = cached.timeoutMinutes
    const reported = await getProfilePinTimeout(profileId)
    // A late response must not mutate a replacement PIN or resurrect expiry.
    if (pinCache.get(profileId) !== cached) continue
    if (reported !== null && cached.timeoutMinutes === requestedTimeout) {
      cached.timeoutMinutes = reported
      pinTimeouts.set(profileId, reported)
      persistPinCache()
    }
    checkLocalTimeouts()
  }
}

// The roster is shared pre-unlock metadata. The periodic idle check accepts
// one only slightly younger than its own interval, so it still notices a
// limit changed elsewhere; one roster read serves every cached profile.
const PIN_POLICY_MAX_AGE_MS = IDLE_CHECK_INTERVAL_MS / 2
const PIN_REQUIREMENT_MAX_AGE_MS = 30_000

/**
 * Get the PIN idle timeout for a profile (in minutes).
 * Returns null if profile has no PIN configured.
 */
async function getProfilePinTimeout(profileId) {
  try {
    // The shared roster request is itself bounded and aborted on expiry, so
    // a lost request is replaced by the next check rather than joined again.
    const data = await readProfiles({ maxAgeMs: PIN_POLICY_MAX_AGE_MS })
    const profile = data.profiles?.find(p => p.id === profileId)
    return profile?.has_pin ? (profile.pin_idle_timeout_minutes || 30) : null
  } catch {
    return null
  }
}

/**
 * Check if a profile requires PIN entry.
 * Propagates roster fetch failures so callers fail closed rather than
 * assuming an unreachable profile has no PIN.
 */
async function profileRequiresPin(profileId) {
  if (!profileId) {
    throw new Error('Failed to verify profile PIN requirement: missing profile id')
  }
  const data = await readProfiles({ maxAgeMs: PIN_REQUIREMENT_MAX_AGE_MS })
  if (!Array.isArray(data?.profiles)) {
    throw new Error('Failed to verify profile PIN requirement: invalid profiles response')
  }
  const profile = data.profiles.find(p => p.id === profileId)
  if (!profile || typeof profile.has_pin !== 'boolean') {
    throw new Error(`Failed to verify profile PIN requirement: invalid or missing profile "${profileId}"`)
  }
  return profile.has_pin
}

/**
 * Check if we have a valid cached PIN for a profile.
 */
function hasCachedPin(profileId) {
  return getCachedPin(profileId) !== null
}

/**
 * Get the cached PIN for a profile.
 */
function getCachedPin(profileId) {
  const cached = pinCache.get(profileId)
  if (!cached) return null
  if (expirePin(profileId, cached)) {
    scheduleIdleDeadline()
    return null
  }
  return cached.pin
}

/**
 * Cache a PIN for a profile. `reauthorize` follows a PIN set or change on
 * the server: the stored hash is new even if the digits are not, so the
 * live-update socket re-proves it whatever it presented before.
 */
function cachePin(profileId, pin, { reauthorize = false } = {}) {
  const previous = pinCache.get(profileId)
  pinCache.set(profileId, {
    pin,
    lastActivity: Date.now(),
    timeoutMinutes: pinTimeouts.get(profileId) ?? previous?.timeoutMinutes ?? DEFAULT_TIMEOUT_MINUTES,
  })
  persistPinCache()
  scheduleIdleDeadline()
  syncNativePrivacyProtection()
  if (profileId === getCurrentProfileId() && !contentVisible()) coverPrivateContent()
  // The live-update socket proves the PIN too; it reconnects with this one.
  if (typeof window !== 'undefined') {
    window.dispatchEvent(new CustomEvent('pin-cached', { detail: { profileId, reauthorize } }))
  }
}

/**
 * Clear the cached PIN for a profile.
 */
function clearCachedPin(profileId) {
  pinCache.delete(profileId)
  persistPinCache()
  invalidateSettingsSnapshots()
  scheduleIdleDeadline()
  syncNativePrivacyProtection()
  // The live-update socket stops presenting it too.
  if (typeof window !== 'undefined') {
    window.dispatchEvent(new CustomEvent('pin-cleared', { detail: { profileId } }))
  }
}

/**
 * The server refused `pin` for a profile (it changed elsewhere): forget it
 * and lock, as an expired PIN does. A different PIN cached since is kept.
 */
function rejectCachedPin(profileId, pin) {
  const cached = pinCache.get(profileId)
  if (!cached || (pin != null && cached.pin !== pin)) return
  pinCache.delete(profileId)
  persistPinCache()
  invalidateSettingsSnapshots()
  scheduleIdleDeadline()
  syncNativePrivacyProtection()
  if (profileId === getCurrentProfileId()) {
    coverPrivateContent()
    window.dispatchEvent(new CustomEvent('pin-auto-locked', { detail: { profileId } }))
    void revealPrivateContent()
  }
}

/**
 * Clear all cached PINs.
 */
function clearAllCachedPins() {
  pinCache.clear()
  persistPinCache()
  invalidateSettingsSnapshots()
  scheduleIdleDeadline()
  syncNativePrivacyProtection()
}

/**
 * Request PIN entry from the user.
 * Shows the PIN modal and returns a promise that resolves when PIN is entered.
 *
 * @param {string} profileId - The profile ID requiring PIN
 * @returns {Promise<string>} - Resolves with the entered PIN, rejects if cancelled
 */
function requestPin(profileId) {
  return new Promise((resolve, reject) => {
    pinModalProfileId.value = profileId
    pinModalError.value = ''
    pinModalCallback.value = { resolve, reject }
    showPinModal.value = true
  })
}

/**
 * Submit PIN from the modal.
 * Verifies with backend and caches if valid.
 *
 * @param {string} pin - The PIN entered by user
 */
async function submitPin(pin) {
  const profileId = pinModalProfileId.value
  if (!profileId) return

  try {
    // Verify PIN with backend
    const response = await fetch(`${getApiBase()}/profiles/${profileId}/verify-pin`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Profile-ID': profileId
      },
      body: JSON.stringify({ pin })
    })

    if (response.ok) {
      // Cache the PIN
      cachePin(profileId, pin)
      showPinModal.value = false
      pinModalError.value = ''

      // Resolve the promise
      if (pinModalCallback.value) {
        pinModalCallback.value.resolve(pin)
        pinModalCallback.value = null
      }
    } else {
      // A dropped or slow connection is not a wrong PIN.
      const data = connectionFailure(response) ? {} : await response.json().catch(() => ({}))
      pinModalError.value = pinVerificationError(response, data.detail)
    }
  } catch (error) {
    // A reset or refused connection rejects the fetch itself.
    pinModalError.value = 'Could not reach the server'
    console.error('[PinLock] PIN verification error:', error)
  }
}

/**
 * Cancel PIN entry.
 */
function cancelPinEntry() {
  showPinModal.value = false
  pinModalError.value = ''

  // Reject the promise
  if (pinModalCallback.value) {
    pinModalCallback.value.reject(new Error('PIN entry cancelled'))
    pinModalCallback.value = null
  }
}

/**
 * Ensure PIN is available for a profile before proceeding.
 * If profile requires PIN and none is cached, prompts user.
 * Propagates errors if profile PIN status cannot be verified.
 *
 * @param {string} profileId - The profile ID to check
 * @returns {Promise<string|null>} - The PIN if required, null if no PIN needed
 */
async function ensurePinForProfile(profileId) {
  const requiresPin = await profileRequiresPin(profileId)
  if (!requiresPin) {
    return null
  }

  // Check cache
  if (hasCachedPin(profileId)) {
    updateActivity(profileId)
    return getCachedPin(profileId)
  }

  // Request PIN from user
  return requestPin(profileId)
}

/**
 * Composable hook for PIN lock functionality.
 */
export function usePinLock() {
  // Start idle tracking when composable is used
  startIdleTracking()

  return {
    // Modal state (readonly)
    showPinModal: readonly(showPinModal),
    pinModalProfileId: readonly(pinModalProfileId),
    pinModalError: readonly(pinModalError),

    // Cache operations
    hasCachedPin,
    getCachedPin,
    cachePin,
    clearCachedPin,
    clearAllCachedPins,

    // Modal operations
    requestPin,
    submitPin,
    cancelPinEntry,

    // Profile checks
    profileRequiresPin,
    ensurePinForProfile,

    // Activity tracking
    updateActivity,
    startIdleTracking,
    stopIdleTracking,
  }
}

// Export individual functions for use outside composable
export {
  syncPinTimeouts,
  syncNativePrivacyProtection,
  hasCachedPin,
  getCachedPin,
  cachePin,
  clearCachedPin,
  rejectCachedPin,
  clearAllCachedPins,
  profileRequiresPin,
  ensurePinForProfile,
  requestPin,
  submitPin,
  cancelPinEntry,
  updateActivity,
  startIdleTracking,
  stopIdleTracking,
  showPinModal,
  pinModalProfileId,
  pinModalError,
}
