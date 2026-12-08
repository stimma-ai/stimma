/**
 * Edited prints: the editor's stack replayed over a print base.
 *
 * A print edited in the image editor keeps its program. When its controls
 * change, the server renders a new base and the stack replays over it here,
 * with the editor's own compositor, wherever that happens: the editor, the
 * Controls in the slideshow or a chat, an export, or a replay the agent asked
 * for. The document's size stays its coordinate space; a base rendered at
 * another resolution replays the stack scaled to it.
 */
import axios from 'axios'
import { getApiBase } from '../../apiConfig'
import { getCurrentProfileId } from '../../composables/useProfile'
import { getCachedPin } from '../../composables/usePinLock'
import { useMediaApi } from '../../composables/useMediaApi'
import { StackCompositor } from './useStackCompositor'
import { stackPayloadUrl } from './stackPayloadUrl'
import type { StackDocument } from './types'

export const PRINT_EDITS_FORMAT = 'scalable_image.edits'

export interface PrintEdits {
  media_id: number
  print_media_id: number
  working_document_id: number
  document: StackDocument
  /** Payload refs the document names -> the copies frozen when the version was saved. */
  payloads?: Record<string, string>
}

/** Whether a library item is a print edited in the image editor. */
export function isEditedPrint(item: any): boolean {
  const sidecars = item?.sidecars
  return Array.isArray(sidecars)
    && sidecars.some((s: any) => s?.format === PRINT_EDITS_FORMAT && s?.status === 'available')
}

const records = new Map<number, Promise<PrintEdits>>()

/** An edited print's stack. A version's stack never changes, so it is fetched once. */
export function fetchPrintEdits(mediaId: number): Promise<PrintEdits> {
  let record = records.get(mediaId)
  if (!record) {
    record = axios.get(`${getApiBase()}/media/${mediaId}/print-edits`).then(({ data }) => data as PrintEdits)
    record.catch(() => records.delete(mediaId))
    records.set(mediaId, record)
  }
  return record
}

/**
 * The document rendered at `scale` × its own size.
 *
 * Payload anchors stay in document pixels; the compositor carries them through
 * `_preview_scale`. Pixel-sized settings (feathers, blur and sharpen radii,
 * grain) scale with it so a region reads the same at any size.
 */
export function scaleDocument(doc: StackDocument, scale: number): StackDocument {
  const scaled = JSON.parse(JSON.stringify(doc))
  scaled.canvas = {
    width: Math.max(1, Math.round(doc.canvas.width * scale)),
    height: Math.max(1, Math.round(doc.canvas.height * scale)),
  }
  scaled._preview_scale = scale
  for (const op of scaled.edits ?? []) {
    if (op.class === 'patch' && op.blend?.feather_px) {
      op.blend.feather_px *= scale
    }
    if (op.exec?.kind !== 'retouch-regions') continue
    for (const region of op.regions ?? []) {
      if (!region.settings) continue
      region.settings.feather_px = (region.settings.feather_px ?? 0) * scale
      if (region.settings.blur) region.settings.blur *= scale
      if (region.settings.sharpenRadius) {
        region.settings.sharpenRadius = Math.max(0.5, region.settings.sharpenRadius * scale)
      }
      if (region.settings.grainSize) {
        region.settings.grainSize = Math.max(0, (1 + region.settings.grainSize / 12) * scale * 12 - 12)
      }
    }
  }
  return scaled
}

export function loadImage(url: string): Promise<HTMLImageElement> {
  return new Promise((resolve, reject) => {
    const img = new Image()
    img.crossOrigin = 'anonymous'
    img.onload = () => resolve(img)
    img.onerror = () => reject(new Error(`failed to load ${url}`))
    img.src = url
  })
}

/** A library image's full pixels, by media id. */
export function loadMediaImage(mediaId: number): Promise<HTMLImageElement> {
  return loadImage(useMediaApi().getMediaFileUrl(Number(mediaId)))
}

function sourceSize(source: CanvasImageSource): { width: number; height: number } {
  const anySource = source as any
  return {
    width: Number(anySource.naturalWidth || anySource.width || 0),
    height: Number(anySource.naturalHeight || anySource.height || 0),
  }
}

/**
 * Replay a stack over a base image. The base may be any resolution of the
 * document: the result is the stack at that resolution.
 */
export async function replayStack(
  document: StackDocument,
  documentId: number,
  base: CanvasImageSource,
  frozen: Record<string, string> = {},
): Promise<HTMLCanvasElement> {
  const profileId = getCurrentProfileId()
  const pin = getCachedPin(profileId)
  const payloads = new Map<string, Promise<HTMLImageElement>>()
  const compositor = new StackCompositor({
    loadBase: async () => base,
    loadPayload: (ref: string, revision = 0) => {
      const key = `${ref}@${revision}`
      let image = payloads.get(key)
      if (!image) {
        image = loadImage(stackPayloadUrl(getApiBase(), documentId, frozen[ref] ?? ref, profileId, revision, pin))
        payloads.set(key, image)
      }
      return image
    },
  }, { stageCacheBytes: 0, headCacheBytes: 0, strict: true })
  const { width } = sourceSize(base)
  const scale = width / Math.max(1, document.canvas.width)
  const doc = Math.abs(scale - 1) > 1e-3 ? scaleDocument(document, scale) : document
  const result = await compositor.render(doc)
  // A replay missing an edit is not the version: say so rather than keep it.
  if (compositor.failedOpIds.size) throw new Error('Some edits could not be replayed.')
  return result
}

/** An edited print's stack replayed over another render of its print. */
export async function replayPrintEdits(record: PrintEdits, base: CanvasImageSource): Promise<HTMLCanvasElement> {
  return replayStack(record.document, record.working_document_id, base, record.payloads ?? {})
}

export function canvasBlob(canvas: HTMLCanvasElement, type = 'image/png', quality?: number): Promise<Blob> {
  return new Promise((resolve, reject) => {
    canvas.toBlob(blob => (blob ? resolve(blob) : reject(new Error('Could not encode the image'))), type, quality)
  })
}

/**
 * Save an edited print whose controls changed: render the new base, replay
 * the stack over it, and keep that as the next version.
 */
export async function saveEditedPrintVersion(
  mediaId: number,
  { props, palette = null, note = '', chatId = null }: {
    props: Record<string, any>
    palette?: { name: string; colors: string[] } | null
    note?: string
    chatId?: number | string | null
  },
) {
  const record = await fetchPrintEdits(mediaId)
  const { data: base } = await axios.post(`${getApiBase()}/media/${mediaId}/print-base`, { props, palette })
  const replayed = await replayPrintEdits(record, await loadMediaImage(base.media_id))
  const form = new FormData()
  form.append('file', await canvasBlob(replayed), 'edited.png')
  form.append('base_media_id', String(base.media_id))
  form.append('note', note)
  if (chatId != null) form.append('chat_id', String(chatId))
  const { data } = await axios.post(`${getApiBase()}/media/${mediaId}/print-edit-revision`, form)
  return data
}
