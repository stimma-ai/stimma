import { computed, onScopeDispose, reactive, watch, type ComputedRef } from 'vue'
import { makeStorageKey } from '../utils/storageKeys'
import { syncedStorage } from '../utils/workspaceStore'
import type { OffValues } from '../utils/gridToggles'

// One live copy per grid, so the panel and the slideshow over it agree.
const states = reactive<Record<string, OffValues>>({})

function parse(raw: string | null): OffValues {
  try {
    const value = raw ? JSON.parse(raw) : null
    if (!value || typeof value !== 'object') return {}
    return Object.fromEntries(Object.entries(value).filter(([, off]) => Array.isArray(off))) as OffValues
  } catch {
    return {}
  }
}

/** What's switched off in a grid. Kept with the workspace, so a grid is as you left it. */
export function useGridToggles(viewId: () => string | number | null) {
  const key: ComputedRef<string | null> = computed(() => {
    const id = viewId()
    return id === null || id === '' ? null : makeStorageKey('grid_toggles', id)
  })
  let unsubscribe: (() => void) | null = null
  watch(key, value => {
    unsubscribe?.()
    unsubscribe = null
    if (!value) return
    states[value] = parse(syncedStorage.getItem(value))
    unsubscribe = syncedStorage.subscribe(value, raw => { states[value] = parse(raw) })
  }, { immediate: true, flush: 'sync' })
  onScopeDispose(() => unsubscribe?.())

  const off = computed<OffValues>(() => (key.value && states[key.value]) || {})

  function setOff(next: OffValues) {
    if (!key.value) return
    const kept = Object.fromEntries(Object.entries(next).filter(([, values]) => values.length))
    states[key.value] = kept
    if (Object.keys(kept).length) syncedStorage.setItem(key.value, JSON.stringify(kept))
    else syncedStorage.removeItem(key.value)
  }

  return { off, setOff }
}
