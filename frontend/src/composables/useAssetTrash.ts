import { useAssetApi } from './useAssetApi'
import { getCurrentProfileId, useProfile } from './useProfile'
import { useMultiDevice } from './useMultiDevice'
import { getApiBase } from '../apiConfig'
import { addToast } from './useToasts'

/** One Undo contract for asset trash actions, independent of the current view. */
export function useAssetTrash() {
  const { trashMany, restoreMany, permanentlyDeleteMany } = useAssetApi()
  const { activeDeviceId } = useMultiDevice()
  const { currentDbGuid } = useProfile()

  async function trashAssetsWithUndo(assetIds: number[]) {
    const ids = [...new Set(assetIds)]
    const profile = getCurrentProfileId()
    const api = getApiBase()
    const device = activeDeviceId.value
    const database = currentDbGuid.value
    const result = await trashMany(ids)
    // The server returns only assets actually changed. Never restore an asset
    // that was already in Trash when this action began.
    const changed: number[] = result.asset_ids || []
    if (!changed.length) return result
    let restoring = false
    addToast(`Moved ${changed.length} ${changed.length === 1 ? 'asset' : 'assets'} to Trash`, 'info', 8000, {
      label: 'Undo',
      onClick: async () => {
        if (restoring) return
        if (profile !== getCurrentProfileId() || api !== getApiBase() || device !== activeDeviceId.value || (database && database !== currentDbGuid.value)) {
          addToast('Switch back to the original profile and server to restore these assets from Trash.', 'warning', 8000)
          return
        }
        restoring = true
        try {
          const restored = await restoreMany(changed)
          const count = restored.asset_ids?.length ?? 0
          if (count === changed.length) {
            addToast(`Restored ${count} ${count === 1 ? 'asset' : 'assets'}`, 'success')
          } else {
            addToast(`Restored ${count} of ${changed.length} assets. Some could not be restored; check Trash.`, 'warning', 8000)
          }
        } catch {
          restoring = false
          addToast('Could not undo. You can restore these assets from Trash.', 'error', 8000)
        }
      },
    })
    return result
  }

  /**
   * Skip Trash: queue the assets for permanent deletion. The server only
   * deletes assets that are in Trash, so trash them first. The caller resumes
   * once they are in Trash, exactly as for a plain trash; the queue request
   * follows, and if it fails the assets stay in Trash.
   */
  async function deleteAssetsPermanently(assetIds: number[]) {
    const ids = [...new Set(assetIds)]
    if (!ids.length) return null
    const profileId = getCurrentProfileId()
    const api = getApiBase()
    const device = activeDeviceId.value
    const database = currentDbGuid.value
    const result = await trashMany(ids, { profileId })
    // Never queue ids against a different profile, server or database than
    // the one these assets were trashed in.
    if (profileId !== getCurrentProfileId() || api !== getApiBase() || device !== activeDeviceId.value || (database && database !== currentDbGuid.value)) return result
    void queuePermanentDeletion(ids, profileId)
    return result
  }

  async function queuePermanentDeletion(ids: number[], profileId: string) {
    // One attempt, pinned to the trashing profile. If it fails (say one id
    // could not be trashed), the assets stay in Trash.
    try {
      const response = await permanentlyDeleteMany(ids, { profileId })
      const accepted = response?.accepted ?? ids.length
      addToast(`Permanently deleting ${accepted} ${accepted === 1 ? 'asset' : 'assets'}`, 'info')
    } catch {
      addToast('Could not delete permanently. The assets are in Trash.', 'error', 8000)
    }
  }

  /** Trash with Undo, or skip Trash when `permanent` is set. */
  function removeAssets(assetIds: number[], permanent = false) {
    return permanent ? deleteAssetsPermanently(assetIds) : trashAssetsWithUndo(assetIds)
  }

  return { trashAssetsWithUndo, deleteAssetsPermanently, removeAssets }
}
