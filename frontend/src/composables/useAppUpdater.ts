import axios from 'axios'
import { computed, ref, shallowRef, watch } from 'vue'
import { isDesktop, getApiBase } from '../apiConfig'
import { desktop } from '../desktop'
import type { DesktopUpdate } from '../desktop'
import { SERVER_UPDATE_CHECK_STARTED, triggerServerUpdateCheck } from '../utils/serverUpdateCheck'
import { useTelemetry } from './useTelemetry'
import { addToast } from './useToasts'
import { isPrivacyLockdownActive, usePrivacyLockdown } from './usePrivacyLockdown'

const { track } = useTelemetry()
const { privacyLockdownActive } = usePrivacyLockdown()

type LegacyUpdatePolicy = 'auto_minor_prompt_major' | 'auto_all'
// automatic: download + install in the background, apply on next launch.
// prompt_all: check + notify, user chooses when to install.
// manual: no scheduled checks; only the explicit "Check now" button.
type UpdatePolicy = 'automatic' | 'prompt_all' | 'manual'

const UPDATE_POLICIES: UpdatePolicy[] = ['automatic', 'prompt_all', 'manual']

interface StoredPolicy {
  mode?: UpdatePolicy | LegacyUpdatePolicy
}

interface StoredSkipVersion {
  version?: string
}

// How a staged update is applied. On macOS / Linux-AppImage the package is
// swapped in place and takes effect on the next launch, so we just relaunch.
// On Windows the NSIS installer must run with the app closed, so applying =
// running install() (which tears down + relaunches the app).
type ApplyAction = 'relaunch' | 'install'

// Coarse platform check. WebView2 (Windows) always reports "Windows" in the UA;
// WKWebView (macOS) and WebKitGTK (Linux) do not. Good enough to branch install
// behavior, and avoids pulling in @tauri-apps/plugin-os.
function isWindowsPlatform(): boolean {
  return typeof navigator !== 'undefined' && /Windows/i.test(navigator.userAgent)
}

const POLICY_PREF_KEY = 'app_updates_policy'
const SKIP_PREF_KEY = 'app_updates_skip_version'
const LAST_CHECK_PREF_KEY = 'app_updates_last_checked_at'

const policy = ref<UpdatePolicy>('automatic')
// The first load attempt has finished, whether or not it could read anything.
const loadedPrefs = ref(false)
// The stored preferences were actually read. A PIN-locked profile refuses them,
// so until this is true every check tries again.
let prefsRead = false
const isChecking = ref(false)
const downloading = ref(false)
const lastCheckedAt = ref<string | null>(null)
const availableUpdate = shallowRef<DesktopUpdate | null>(null)
const downloadedVersion = ref<string | null>(null)
// Set once an update has been downloaded in the background (automatic mode) and
// is waiting to be applied. On mac/linux it is already installed and only needs
// a relaunch; on Windows the installer still has to run (see pendingApply).
const stagedVersion = ref<string | null>(null)
const pendingApply = ref<ApplyAction | null>(null)
const currentVersion = ref('0.0.0')
let recheckAfterCurrentInstall = false

// Cross-window mirroring. Only one window runs the update loop (the Web Lock
// owner in App.vue) and holds the live Tauri update resource; it broadcasts
// display state so every profile window shows the update pill, and executes
// download/apply actions forwarded from the other windows.
interface MirroredUpdateState {
  hasUpdate: boolean
  availableVersion: string | null
  stagedVersion: string | null
  pendingApply: ApplyAction | null
  isDownloading: boolean
  isChecking: boolean
  lastCheckedAt: string | null
}
const remoteState = ref<MirroredUpdateState | null>(null)
let isUpdaterOwner = false
// True once another window has identified itself as the owner; updater
// actions are forwarded there instead of duplicating work (and Rust-side
// update resources) locally.
let remoteOwnerSeen = false
const updaterChannel =
  typeof BroadcastChannel !== 'undefined' ? new BroadcastChannel('stimma-updater') : null

function publishUpdaterState(): void {
  if (!isUpdaterOwner || !updaterChannel) return
  updaterChannel.postMessage({
    type: 'state',
    state: {
      hasUpdate: availableUpdate.value !== null,
      availableVersion: availableUpdate.value?.version ?? null,
      stagedVersion: stagedVersion.value,
      pendingApply: pendingApply.value,
      isDownloading: downloading.value,
      isChecking: isChecking.value,
      lastCheckedAt: lastCheckedAt.value,
    },
  })
}

/**
 * Called by the window that acquired the updater loop lock. Ownership can
 * move to another window when the previous owner closes.
 */
export function markUpdaterOwner(): void {
  isUpdaterOwner = true
  remoteState.value = null
  publishUpdaterState()
}

if (updaterChannel) {
  updaterChannel.onmessage = (event: MessageEvent) => {
    const message = event.data
    if (!message?.type) return
    if (message.type === 'state' && !isUpdaterOwner) {
      remoteOwnerSeen = true
      remoteState.value = message.state
    } else if (message.type === 'request-state') {
      publishUpdaterState()
    } else if (message.type === 'download' && isUpdaterOwner) {
      void downloadAndInstallUpdate()
    } else if (message.type === 'apply' && isUpdaterOwner) {
      void restartToApply()
    } else if (message.type === 'check' && isUpdaterOwner) {
      void checkForUpdates(message.trigger ?? 'manual')
    } else if (message.type === 'update-error' && typeof message.message === 'string') {
      addToast(message.message, 'error', 0)
    } else if (message.type === 'policy') {
      // Keep every window's in-memory policy in step with a change made in
      // any of them (the preference itself is stored once, backend-side).
      if (UPDATE_POLICIES.includes(message.mode)) {
        policy.value = message.mode
      }
    }
  }
  // A window created after the owner last broadcast needs the current state.
  updaterChannel.postMessage({ type: 'request-state' })
}

function reportUpdateFailure(message: string): void {
  addToast(message, 'error', 0)
  // Actions can originate in a different profile window. Show the failure
  // there as well, rather than only logging it in the updater-owner window.
  updaterChannel?.postMessage({ type: 'update-error', message })
}

async function getPreference<T>(key: string): Promise<T | null> {
  try {
    const response = await axios.get(`${getApiBase()}/preferences/${key}`)
    return response.data?.value ?? null
  } catch (error: any) {
    if (error?.response?.status === 404) return null
    throw error
  }
}

async function setPreference(key: string, value: Record<string, any>): Promise<void> {
  await axios.put(`${getApiBase()}/preferences/${key}`, value)
}

async function loadPreferences(): Promise<void> {
  if (!isDesktop() || prefsRead) return
  try {
    currentVersion.value = await desktop.getAppVersion()
  } catch {
    currentVersion.value = '0.0.0'
  }

  try {
    const [storedPolicy, storedSkip, storedLastChecked] = await Promise.all([
      getPreference<StoredPolicy>(POLICY_PREF_KEY),
      getPreference<StoredSkipVersion>(SKIP_PREF_KEY),
      getPreference<{ checked_at?: string }>(LAST_CHECK_PREF_KEY)
    ])

    const storedMode = storedPolicy?.mode
    if (storedMode && UPDATE_POLICIES.includes(storedMode as UpdatePolicy)) {
      policy.value = storedMode as UpdatePolicy
    } else if (storedMode) {
      // Migrate a legacy policy to the closest current one.
      const mapped: UpdatePolicy =
        storedMode === 'auto_all' || storedMode === 'auto_minor_prompt_major'
          ? 'automatic'
          : 'prompt_all'
      policy.value = mapped
      await setPreference(POLICY_PREF_KEY, { mode: mapped })
    }
    if (storedSkip?.version) {
      downloadedVersion.value = storedSkip.version
    }
    // A check made while preferences were unreadable is newer than the stored one.
    if (storedLastChecked?.checked_at && !lastCheckedAt.value) {
      lastCheckedAt.value = storedLastChecked.checked_at
    }
    prefsRead = true
  } catch (error) {
    console.error('[updater] Failed to load preferences:', error)
  } finally {
    loadedPrefs.value = true
  }
}

async function setUpdatePolicy(nextPolicy: UpdatePolicy): Promise<void> {
  const previous = policy.value
  policy.value = nextPolicy
  updaterChannel?.postMessage({ type: 'policy', mode: nextPolicy })
  await setPreference(POLICY_PREF_KEY, { mode: nextPolicy })

  // Switching into a checking mode should take effect immediately rather than
  // waiting for the next scheduled tick / app restart.
  if (nextPolicy !== 'manual' && previous !== nextPolicy) {
    void checkForUpdates('auto')
  }
}

async function saveLastCheckedAt(): Promise<void> {
  const checkedAt = new Date().toISOString()
  lastCheckedAt.value = checkedAt
  // Checks keep running after the profile auto-locks, when the server refuses
  // preference writes. Failing to record the time must not lose the update.
  try {
    await setPreference(LAST_CHECK_PREF_KEY, { checked_at: checkedAt })
  } catch (error) {
    console.warn('[updater] Could not save the last check time:', error)
  }
}

async function checkForUpdates(trigger: 'manual' | 'auto' = 'auto'): Promise<void> {
  if (!isDesktop() || isPrivacyLockdownActive()) return
  // Non-owner window: run the check in the owner window, which holds the
  // update resources and broadcasts the outcome back. Running it locally
  // would duplicate the resource and, in automatic mode, the download.
  if (!isUpdaterOwner && remoteOwnerSeen && updaterChannel) {
    updaterChannel.postMessage({ type: 'check', trigger })
    return
  }
  await loadPreferences()
  if (isPrivacyLockdownActive() || isChecking.value) return
  // The loop may have started before a stored manual policy could be read.
  if (trigger === 'auto' && policy.value === 'manual') return
  // A canary package can still be downloading when the next scheduled check
  // fires. Do not race two updater resources against the app bundle; check
  // again as soon as the current background install finishes instead.
  if (downloading.value) {
    if (policy.value === 'automatic' && !isWindowsPlatform()) {
      recheckAfterCurrentInstall = true
    }
    return
  }

  isChecking.value = true
  // Keep a connected headless server's available-version state in step with
  // every real client updater check. This is deliberately best-effort: an
  // offline or desktop-managed backend must not hold up the client check,
  // so it runs alongside it; the check as a whole ends when both have.
  const companion = triggerServerUpdateCheck(getApiBase()).then(async started => {
    if (!started) return
    // Let the status view follow the check without steady idle polling.
    // Listeners add the status reads they start, so this check also ends
    // only once those have answered.
    const followUps: Promise<unknown>[] = []
    window.dispatchEvent(new CustomEvent(SERVER_UPDATE_CHECK_STARTED, { detail: { followUps } }))
    await Promise.allSettled(followUps)
  })
  try {
    const update = await desktop.checkForUpdate()
    await saveLastCheckedAt()

    track('update_checked', { trigger })

    if (!update) {
      availableUpdate.value = null
      return
    }

    track('update_available', { version: update.version })

    if (downloadedVersion.value && downloadedVersion.value === update.version) {
      try { await update.close() } catch { /* best-effort */ }
      return
    }
    // A newer build superseded whatever we had staged — discard it and re-stage
    // the new one (frees the old resource on Windows; re-installs over it on
    // mac/linux).
    if (stagedVersion.value && stagedVersion.value !== update.version) {
      await resetStaged()
    }
    // This exact version is already staged and waiting on a restart.
    if (stagedVersion.value === update.version) {
      // check() creates a fresh Rust resource each time. The staged package is
      // already on disk (or, on Windows, retained by availableUpdate), so this
      // duplicate handle must not accumulate while the old process stays open.
      try { await update.close() } catch { /* best-effort */ }
      return
    }

    availableUpdate.value = update

    // Automatic mode: stage the update. stageUpdate never tears down a running
    // session and never holds an installer in memory — see its per-platform notes.
    if (policy.value === 'automatic') {
      void stageUpdate()
    }
  } catch (error) {
    console.error('[updater] Failed checking for updates:', error)
  } finally {
    isChecking.value = false
    await companion
  }
}

// Automatic mode: stage an available update without tearing down the running
// session. How we stage differs by platform, because the plugin buffers the
// whole package in process memory and can only install within the same process:
//   - macOS / Linux-AppImage: install() swaps the bundle in place and the
//     running process keeps old code until relaunch. We download + install now
//     (memory freed immediately) and apply on the next launch. Any relaunch
//     picks it up — see restartToApply / "Restart to finish".
//   - Windows: the NSIS installer must run with the app closed, and we refuse
//     to hold a ~hundreds-of-MB installer in RAM waiting for a restart. So we
//     do NOT pre-download; we just surface a one-click "Restart to update" and
//     download + install at that moment (see restartToApply). This also means
//     no repeated background downloads across launches.
async function stageUpdate(): Promise<void> {
  if (
    isPrivacyLockdownActive()
    || !availableUpdate.value
    || downloading.value
    || stagedVersion.value
  ) return

  const update = availableUpdate.value
  const version = update.version

  if (isWindowsPlatform()) {
    // Nothing downloaded yet — keep the Update handle so restartToApply can
    // download + install it on demand.
    stagedVersion.value = version
    pendingApply.value = 'install'
    track('update_staged', { version, mode: 'automatic' })
    return
  }

  downloading.value = true
  try {
    await update.download()
    await update.install()
    stagedVersion.value = version
    pendingApply.value = 'relaunch'
    availableUpdate.value = null
    track('update_installed', { version, mode: 'automatic' })
    // Free the Rust-side resource; we no longer need the buffered package.
    try { await update.close() } catch { /* best-effort */ }
  } catch (error) {
    console.error('[updater] Background staging failed:', error)
  } finally {
    downloading.value = false
    if (recheckAfterCurrentInstall) {
      recheckAfterCurrentInstall = false
      void checkForUpdates('auto')
    }
  }
}

// Drop a staged update (superseded or being replaced) and free its resource.
async function resetStaged(): Promise<void> {
  if (availableUpdate.value) {
    try { await availableUpdate.value.close() } catch { /* best-effort */ }
  }
  availableUpdate.value = null
  stagedVersion.value = null
  pendingApply.value = null
}

async function downloadAndInstallUpdate(): Promise<void> {
  // Non-owner window: the live update resource lives in the owner window —
  // forward the action there.
  if (!availableUpdate.value && remoteState.value?.hasUpdate && updaterChannel) {
    updaterChannel.postMessage({ type: 'download' })
    return
  }
  if (isPrivacyLockdownActive() || !availableUpdate.value || downloading.value) return

  const version = availableUpdate.value.version
  downloading.value = true
  try {
    await availableUpdate.value.downloadAndInstall()
    track('update_installed', { version, mode: 'prompt' })
    await relaunchApp()
  } catch (error) {
    console.error('[updater] Download/install failed:', error)
    downloading.value = false
    reportUpdateFailure('Could not install the update. Your current version is still running. Please try again or check for updates in Settings.')
  }
}

// Apply a staged update. On Windows this is where the installer actually runs:
// we download + install now (bytes live only for the seconds of install), the
// app closes, and the passive installer swaps files and relaunches. On mac/linux
// the package is already installed, so we just relaunch into it.
async function restartToApply(): Promise<void> {
  // Non-owner window: the staged update lives in the owner window — forward
  // the action there (the resulting relaunch restarts every window).
  if (!stagedVersion.value && remoteState.value?.stagedVersion && updaterChannel) {
    updaterChannel.postMessage({ type: 'apply' })
    return
  }
  if (!stagedVersion.value || downloading.value) return

  if (pendingApply.value === 'install' && availableUpdate.value) {
    if (isPrivacyLockdownActive()) return
    const version = stagedVersion.value
    downloading.value = true
    try {
      await availableUpdate.value.downloadAndInstall()
      track('update_installed', { version, mode: 'automatic' })
    } catch (error) {
      // Leave the staged state intact so the button stays actionable.
      console.error('[updater] Download/install failed:', error)
      downloading.value = false
      reportUpdateFailure('Could not install the update. Your current version is still running. Please try again or check for updates in Settings.')
      return
    }
    // The passive installer relaunches; relaunch() is a fallback for the rare
    // path where downloadAndInstall() returns without exiting.
    await relaunchApp()
    return
  }

  await relaunchApp()
}

async function relaunchApp(): Promise<void> {
  try {
    await desktop.relaunch()
  } catch (error) {
    console.error('[updater] Failed to relaunch app:', error)
    downloading.value = false
    reportUpdateFailure('Could not restart Stimma to finish the update. Please quit and reopen Stimma.')
  }
}

const channel = computed(() => (import.meta.env.VITE_STIMMA_RELEASE_CHANNEL || 'sandbox').toLowerCase())
const updateEndpoint = computed(() => import.meta.env.VITE_STIMMA_UPDATE_ENDPOINT || '')
const updatesEnabled = computed(() => isDesktop() && Boolean(updateEndpoint.value))
// Privacy Lockdown is the user-facing reason update activity is disabled even
// when this build also lacks an update endpoint (for example, development
// builds). Keep this independent of updatesEnabled so the UI can affirm the
// privacy guarantee instead of falling through to the build-availability copy.
const updatesBlockedByPrivacyLockdown = computed(() => privacyLockdownActive.value)
// Display state folds in the owner window's broadcast so the update pill
// shows in every window, not just the one running the update loop.
const hasUpdate = computed(
  () => availableUpdate.value !== null || (remoteState.value?.hasUpdate ?? false)
)
const pendingRestart = computed(
  () => stagedVersion.value !== null || remoteState.value?.stagedVersion != null
)
const isDownloading = computed(
  () => downloading.value || (remoteState.value?.isDownloading ?? false)
)
const checkingDisplay = computed(
  () => isChecking.value || (remoteState.value?.isChecking ?? false)
)
const availableVersion = computed(
  () => availableUpdate.value?.version ?? remoteState.value?.availableVersion ?? null
)
const stagedVersionDisplay = computed(
  () => stagedVersion.value ?? remoteState.value?.stagedVersion ?? null
)
const pendingApplyDisplay = computed(
  () => pendingApply.value ?? remoteState.value?.pendingApply ?? null
)
// The owner's timestamp is fresher than this window's boot-time preference read.
const lastCheckedAtDisplay = computed(
  () => remoteState.value?.lastCheckedAt ?? lastCheckedAt.value
)

watch(
  [availableUpdate, stagedVersion, pendingApply, downloading, isChecking, lastCheckedAt],
  publishUpdaterState
)

export function useAppUpdater() {
  return {
    policy,
    channel,
    updateEndpoint,
    updatesEnabled,
    updatesBlockedByPrivacyLockdown,
    loadedPrefs,
    isChecking: checkingDisplay,
    isDownloading,
    currentVersion,
    lastCheckedAt: lastCheckedAtDisplay,
    availableUpdate,
    availableVersion,
    hasUpdate,
    stagedVersion: stagedVersionDisplay,
    pendingRestart,
    pendingApply: pendingApplyDisplay,
    loadPreferences,
    setUpdatePolicy,
    checkForUpdates,
    downloadAndInstallUpdate,
    restartToApply,
  }
}
