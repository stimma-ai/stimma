/**
 * The one place an "Edit" verb turns into a route.
 *
 * Entry points know a Media id because that is what tiles and slideshow frames
 * display. The editor is Asset-keyed, so this helper resolves the owning Asset
 * before navigating. A picture that isn't an Asset yet (one in a chat or on a
 * contact sheet) is kept as one first. Reopening an Asset resumes its one stack
 * document.
 */

import type { Router } from 'vue-router'
import axios from 'axios'
import { useAssetApi } from '../../composables/useAssetApi'
import { addToast } from '../../composables/useToasts'

/**
 * Resolve the Asset a media id belongs to. Entry points hand us a media id
 * because that is what a tile or a slideshow frame knows about.
 */
async function assetIdForMedia(mediaId: number | string, projectId: number | null): Promise<number | null> {
  try {
    const { data } = await axios.get(`/api/media/${mediaId}`)
    if (data?.asset_id) return data.asset_id
    const { asset } = await useAssetApi().promoteContextualMedia(Number(mediaId), projectId)
    return asset?.asset_id ?? null
  } catch {
    return null
  }
}

/** `projectId` is where a picture that has to be kept first is filed. */
export async function openImageEditor(router: Router, mediaId: number | string, projectId: number | null = null) {
  const assetId = await assetIdForMedia(mediaId, projectId)
  if (!assetId) {
    addToast('Could not open this image in the editor.', 'warning')
    return
  }
  await router.push({ name: 'edit-image', params: { assetId: String(assetId) } })
}
