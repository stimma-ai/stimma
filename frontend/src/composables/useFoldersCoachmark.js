/**
 * The one coach mark after setup: on Assets, offering to add the folders
 * where the person keeps images. It becomes due when setup finishes and is
 * shown once. Kept with the workspace, like the setup flag, so another
 * client of the same server doesn't offer it again.
 *
 * While it is due, and for the rest of the session it was shown in, the
 * first-run tour waits: right after setup there is one coach mark, not four.
 */
import { computed, ref } from 'vue'
import { makeGlobalKey } from '../utils/storageKeys'
import { syncedStorage } from '../utils/workspaceStore'

const version = ref(0)
const shownThisSession = ref(false)

function key() {
  return makeGlobalKey('folders_coachmark')
}

const due = computed(() => {
  void version.value
  try {
    return syncedStorage.getItem(key()) === 'due'
  } catch {
    return false
  }
})

/** Setup finished: offer folders next. */
export function markFoldersCoachmarkDue() {
  syncedStorage.setItem(key(), 'due')
  version.value += 1
}

/** Shown and closed, whichever way. */
export function markFoldersCoachmarkSeen() {
  shownThisSession.value = true
  syncedStorage.setItem(key(), 'seen')
  version.value += 1
}

export function useFoldersCoachmark() {
  return {
    due,
    /** The first-run tour stays away while this is true. */
    holdsTour: computed(() => due.value || shownThisSession.value),
  }
}
