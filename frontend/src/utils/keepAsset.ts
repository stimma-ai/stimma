import axios from 'axios'
import { addToast } from '../composables/useToasts'

/**
 * Keep: switch off an asset's auto-trash. The server broadcasts the change, so lists that
 * hold the asset drop their countdown on their own.
 */
export async function keepAsset(assetId: number | null | undefined): Promise<boolean> {
  if (!assetId) return false
  try {
    await axios.delete(`/api/assets/item/${assetId}/expiration`)
    return true
  } catch {
    addToast('Couldn’t keep that image. Try again.', 'error')
    return false
  }
}
