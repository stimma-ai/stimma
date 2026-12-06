import { ref, watch } from 'vue'
import axios from 'axios'
import { getApiBase } from '../apiConfig'
import { useProfile } from './useProfile'
import { useWebSocket } from './useWebSocket'

import {
  FOLLOWUP_MODE_PREF_KEY,
  formatFollowupShortcutHint,
  normalizeFollowupMode,
  oppositeFollowupMode,
  type FollowupMode,
} from '../utils/followupMode'

export {
  FOLLOWUP_MODE_PREF_KEY,
  formatFollowupShortcutHint,
  normalizeFollowupMode,
  oppositeFollowupMode,
  type FollowupMode,
}

const followupMode = ref<FollowupMode>('steer')
const loaded = ref(false)
let initialized = false
let inFlightLoad: Promise<FollowupMode> | null = null

function ensureInitialized() {
  if (initialized) return
  initialized = true
  try {
    const { currentProfileId } = useProfile()
    watch(currentProfileId, () => {
      loaded.value = false
      void loadFollowupMode(true)
    })
  } catch {
    // Allow isolated unit tests without full app bootstrap.
  }
  try {
    useWebSocket().on('preference_updated', (data: { key?: string; value?: unknown }) => {
      if (data?.key === FOLLOWUP_MODE_PREF_KEY) {
        followupMode.value = normalizeFollowupMode(data.value)
        loaded.value = true
      }
    })
  } catch {
    // Allow isolated unit tests without WebSocket runtime.
  }
}

export async function loadFollowupMode(force = false): Promise<FollowupMode> {
  ensureInitialized()
  if (loaded.value && !force) return followupMode.value
  if (inFlightLoad && !force) return inFlightLoad
  inFlightLoad = (async () => {
    try {
      const response = await axios.get(`${getApiBase()}/preferences/${FOLLOWUP_MODE_PREF_KEY}`)
      followupMode.value = normalizeFollowupMode(response.data?.value)
    } catch {
      followupMode.value = 'steer'
    } finally {
      loaded.value = true
      inFlightLoad = null
    }
    return followupMode.value
  })()
  return inFlightLoad
}

export async function setFollowupMode(mode: FollowupMode): Promise<FollowupMode> {
  ensureInitialized()
  const normalized = normalizeFollowupMode(mode)
  const previous = followupMode.value
  followupMode.value = normalized
  loaded.value = true
  try {
    await axios.put(`${getApiBase()}/preferences/${FOLLOWUP_MODE_PREF_KEY}`, { mode: normalized })
    return normalized
  } catch (err) {
    followupMode.value = previous
    throw err
  }
}

export function useFollowupMode() {
  ensureInitialized()
  if (!loaded.value && !inFlightLoad) {
    void loadFollowupMode()
  }
  return {
    followupMode,
    loaded,
    loadFollowupMode,
    setFollowupMode,
    oppositeFollowupMode,
    formatFollowupShortcutHint,
  }
}

/** Test hook. */
export function _resetFollowupModeForTests() {
  followupMode.value = 'steer'
  loaded.value = false
  inFlightLoad = null
}
