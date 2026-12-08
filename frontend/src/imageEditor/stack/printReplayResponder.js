/**
 * Answer the server's requests to replay an edited print.
 *
 * The agent's `draw.rerender` of a print edited in the image editor renders
 * the new base on the server, and the editor's compositor, which lives here,
 * replays the edits over it. Every open window offers; the first answer wins.
 */
import axios from 'axios'
import { getApiBase } from '../../apiConfig'
import { canvasBlob, fetchPrintEdits, loadMediaImage, replayPrintEdits } from './printReplay'

async function replay({ request_id: requestId, edited_media_id: editedMediaId, base_media_id: baseMediaId }) {
  if (!requestId || !editedMediaId || !baseMediaId) return
  try {
    const record = await fetchPrintEdits(Number(editedMediaId))
    const canvas = await replayPrintEdits(record, await loadMediaImage(Number(baseMediaId)))
    const form = new FormData()
    form.append('file', await canvasBlob(canvas), 'replay.png')
    await axios.post(`${getApiBase()}/print-replay/${requestId}`, form)
  } catch (error) {
    // Another window answered first: nothing to say.
    if (error?.response?.status === 409) return
    console.warn('[printReplay] could not replay the edits', error)
    try {
      await axios.post(`${getApiBase()}/print-replay/${requestId}/failed`, {
        detail: 'The edits could not be replayed over the new render.',
      })
    } catch { /* the request times out on its own */ }
  }
}

let unsubscribe = null

export function initPrintReplay(on) {
  // Once per window, however often the app starts its session.
  if (!unsubscribe) unsubscribe = on('print_replay_requested', data => { void replay(data || {}) })
  return unsubscribe
}
