import {
  syncedStorage,
  handleWorkspaceEvent,
  isServerMode,
  getDoc,
  flushWorkspace,
  rehydrate,
  detachProfile,
  storeBlobDoc,
} from '../../src/utils/workspaceStore'
import { activateWorkspace, collectLocalWorkspace } from '../../src/utils/workspaceBoot'
import { putBlob, listBlobKeys } from '../../src/utils/blobStorage'
import { setAppModifier } from '../../src/appConfig'
import { setCurrentProfileId } from '../../src/composables/useProfile'
Object.assign(window, {
  workspace: {
    syncedStorage,
    handleWorkspaceEvent,
    isServerMode,
    getDoc,
    flushWorkspace,
    rehydrate,
    detachProfile,
    storeBlobDoc,
    activateWorkspace,
    collectLocalWorkspace,
    putBlob,
    listBlobKeys,
    setAppModifier,
    setCurrentProfileId,
  },
})
