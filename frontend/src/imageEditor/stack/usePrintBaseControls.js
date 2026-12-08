/**
 * The print's controls in the image editor, under the stack.
 *
 * A change applies, not a draft to save: once a control rests, the print
 * renders again with it, the stack moves onto the new render, and every edit
 * replays over it. Undo is the editor's own; the version is made the way
 * every editor change is, by saving or leaving.
 *
 * Returns the API ScalableControls draws from, so the form is the same one
 * the slideshow and the chat show.
 */
import { computed, ref, toValue, watch } from 'vue'
import axios from 'axios'
import { getApiBase } from '../../apiConfig'
import { getScalableSource } from '../../utils/scalableImage'
import {
  changedProps, controlChangeNote, controlSpecs, sameValue, savedProps,
} from '../../components/scalable/controlSpecs'

const REST_MS = 450

/**
 * @param {() => any} baseItemSource the base print as a library item (with sidecars and the asset's id)
 * @param {() => number|null} documentIdSource the stack document the new base is for
 * @param {(base: {media_id, file_hash, width, height}, note: string) => void} onApply
 * @param {() => number|null} baseIdSource the stack's base media now, which moves before its item loads
 */
export function usePrintBaseControls(baseItemSource, documentIdSource, onApply, baseIdSource = () => null) {
  const item = computed(() => toValue(baseItemSource))
  const source = computed(() => getScalableSource(item.value))
  const specs = computed(() => controlSpecs(item.value))
  const saved = computed(() => savedProps(specs.value, source.value?.props))
  const palettes = computed(() => source.value?.palettes || [])
  const pending = ref({})
  const pendingPalette = ref(null)
  const rendering = ref(false)
  const error = ref('')
  let timer = null
  let serial = 0
  // The render under way, so a save can wait for the change it carries.
  let inflight = null

  // A new base (an applied change, or undo) outdates any render started from
  // the old one at once, and its values are what the controls show.
  watch(() => toValue(baseIdSource), () => {
    serial++
    rendering.value = false
    clearTimeout(timer)
    timer = null
  })
  watch(() => item.value?.id, () => {
    pending.value = {}
    pendingPalette.value = null
  })

  const values = computed(() => ({ ...saved.value, ...pending.value }))
  const changedNames = computed(() => specs.value
    .filter(spec => !sameValue(saved.value[spec.name], values.value[spec.name]))
    .map(spec => spec.name))
  const applied = computed(() => pendingPalette.value || source.value?.palette || null)
  const note = computed(() => controlChangeNote(specs.value, saved.value, values.value, palettes.value))

  function schedule() {
    // A newer value outdates any render in flight: its base is not what is set now.
    serial++
    rendering.value = false
    clearTimeout(timer)
    error.value = ''
    timer = setTimeout(() => { timer = null; inflight = apply() }, REST_MS)
  }

  /**
   * Finish the change being made: render it now if it is waiting for the
   * control to rest, and wait for a render under way. Save and leaving call
   * this first, so the version carries the last value set.
   */
  async function settle() {
    // A change made while waiting starts another render: wait for that too.
    for (let round = 0; round < 10; round++) {
      if (timer) {
        clearTimeout(timer)
        timer = null
        inflight = apply()
      }
      const waiting = inflight
      if (!waiting) return
      await waiting
      if (!timer && inflight === waiting) return
    }
  }

  async function apply() {
    const changes = changedProps(specs.value, saved.value, values.value)
    const mediaId = item.value?.id
    const documentId = toValue(documentIdSource)
    if (!Object.keys(changes).length || mediaId == null || documentId == null) return
    // The controls still show a base the stack has left (undo): nothing to apply to.
    const baseId = toValue(baseIdSource)
    if (baseId != null && baseId !== mediaId) return
    const mine = ++serial
    rendering.value = true
    try {
      const { data } = await axios.post(`${getApiBase()}/media/${mediaId}/print-base`, {
        props: changes,
        palette: pendingPalette.value,
        working_document_id: documentId,
      })
      if (mine !== serial) return
      onApply(data, note.value)
    } catch (err) {
      if (mine === serial) error.value = err?.response?.data?.detail || 'Could not render'
    } finally {
      if (mine === serial) rendering.value = false
    }
  }

  function put(name, value) {
    const next = { ...pending.value }
    if (sameValue(saved.value[name], value)) delete next[name]
    else next[name] = value
    pending.value = next
  }

  function set(name, value) {
    put(name, value)
    schedule()
  }

  function setMany(changes, { palette = null } = {}) {
    for (const [name, value] of Object.entries(changes)) put(name, value)
    pendingPalette.value = palette
    schedule()
  }

  function reset(names) {
    serial++
    rendering.value = false
    if (names == null) pending.value = {}
    else {
      const next = { ...pending.value }
      for (const name of [].concat(names)) delete next[name]
      pending.value = next
    }
    clearTimeout(timer)
    timer = null
    // What is still changed renders on its own.
    if (Object.keys(changedProps(specs.value, saved.value, values.value)).length) schedule()
  }

  const off = computed(() => false)
  const none = () => {}
  return {
    source, specs, saved, values, palettes, applied, changedNames, note, error, rendering,
    // Nothing to save or compare here: a change applies to the stack.
    dirty: off, comparing: off, saving: off, canUndo: off, canRedo: off, edited: off,
    set, setMany, reset, settle, compare: none, save: async () => null, undo: none, redo: none,
  }
}
