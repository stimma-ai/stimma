// A field that is typed into: what is typed is in the draft with every key,
// and only the drawing waits for a pause. The field keeps what was typed until
// the video has caught up, so an answer about earlier keys never takes later
// ones back.
import { ref, watch } from 'vue'
import type { ProductionEditor } from './useProductionEditor'

export function useTyped(editor: ProductionEditor, item: () => string, value: () => string) {
  const text = ref(value())
  let of = item()
  watch(() => [item(), value(), editor.state.updating] as const, () => {
    const other = item() !== of
    of = item()
    if (other || !(editor.state.updating || editor.state.error || editor.state.failure)) text.value = value()
  })
  return text
}
