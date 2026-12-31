/**
 * The one place an "Edit" verb turns into a route.
 *
 * Entry points know a Media id because that is what tiles and slideshow frames
 * display. The editor is Asset-keyed, so this helper resolves the owning Asset
 * before navigating. A picture that isn't an Asset yet (one in a chat or on a
 * contact sheet) is kept as one first. Editing starts from the Asset's current
 * version unless the caller means the exact version it names.
 */

import type { Router } from 'vue-router'
import axios from 'axios'
import { useAssetApi } from '../../composables/useAssetApi'
import { addToast } from '../../composables/useToasts'
import { requestEditor } from './editorRequests'

/**
 * Resolve the Asset a media id belongs to. Entry points hand us a media id
 * because that is what a tile or a slideshow frame knows about.
 */
async function versionForMedia(
  mediaId: number | string,
  projectId: number | null,
): Promise<{ assetId: number; revisionId?: number } | null> {
  try {
    const { data } = await axios.get(`/api/media/${mediaId}`)
    if (data?.asset_id) return { assetId: data.asset_id, revisionId: data.revision_id }
    const { asset } = await useAssetApi().promoteContextualMedia(Number(mediaId), projectId)
    return asset?.asset_id ? { assetId: asset.asset_id } : null
  } catch {
    return null
  }
}

/** `projectId` is where a picture that has to be kept first is filed. */
export async function openImageEditor(
  router: Router,
  mediaId: number | string,
  projectId: number | null = null,
  { exactVersion = false }: { exactVersion?: boolean } = {},
) {
  const version = await versionForMedia(mediaId, projectId)
  if (!version) {
    addToast('Could not open this image in the editor.', 'warning')
    return
  }
  requestEditor(version.assetId, {
    revisionId: exactVersion && version.revisionId ? String(version.revisionId) : undefined,
  })
  await router.push({ name: 'edit-image', params: { assetId: String(version.assetId) } })
}
