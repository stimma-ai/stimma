/**
 * The pure side of a Scalable Image's controls: what the program declares,
 * how a change is described, and how fast to re-render. No Vue, no network,
 * so it can be tested on its own.
 */
import { getScalableSource } from '../../utils/scalableImage.js'
import { matchPalette } from './palettes.js'

// The small preview drawn while a control moves, on its long edge.
export const DRAFT_EDGE = 350
// A full preview this quick is drawn on every change.
export const LIVE_MS = 350
// A small preview this quick is drawn on every change, the full one at rest.
export const DRAFT_LIVE_MS = 600

const TEXT_AREA_AT = 40

// A list prop (several colors, several pictures, several words) has no
// control yet: each control edits one value of the prop's own type.
const isList = spec => /^list\[/.test(String(spec?.type || ''))

function kindOf(name, spec) {
  const type = String(spec?.type || 'str')
  if (name === 'seed') return 'seed'
  if (type === 'media') return 'media'
  if (type === 'bool') return 'boolean'
  if (type === 'int' || type === 'float') return 'number'
  if (spec?.ui?.control === 'color') return 'color'
  if (Array.isArray(spec?.options) && spec.options.length) return 'enum'
  return 'text'
}

/**
 * The controls of an item, in the order its program declares them. Only an
 * asset's version has them: a change is saved as a new version of its asset.
 */
export function controlSpecs(item) {
  if (item?.asset_id == null) return []
  const source = getScalableSource(item)
  const schema = source?.props_schema
  if (!schema || typeof schema !== 'object') return []
  const added = new Set(source.added_props || [])
  return Object.entries(schema)
    .filter(([name, spec]) => name !== 't' && !isList(spec))
    .map(([name, spec]) => {
      const kind = kindOf(name, spec)
      const min = spec?.validation?.min
      const max = spec?.validation?.max
      const span = min != null && max != null ? max - min : null
      const text = String(source.props?.[name] ?? spec?.default ?? '')
      return {
        name,
        kind,
        label: spec?.display_name || name,
        description: spec?.description || '',
        default: spec?.default,
        options: spec?.options || null,
        integer: spec?.type === 'int',
        min,
        max,
        step: spec?.type === 'int' ? 1 : span == null ? 0.1 : span <= 1 ? 0.01 : span <= 20 ? 0.1 : 1,
        multiline: kind === 'text' && (text.includes('\n') || text.length > TEXT_AREA_AT),
        added: added.has(name),
      }
    })
}

const hexByte = value => Math.max(0, Math.min(255, Math.round(Number(value) || 0))).toString(16).padStart(2, '0')

/**
 * A stored color as hex. A version stores the color its program resolved, as
 * channels from 0 to 255; the controls and palettes work in hex.
 */
export function colorToHex(value) {
  if (!Array.isArray(value) || value.length < 3) return value
  const alpha = value.length > 3 ? hexByte(value[3]) : 'ff'
  return '#' + value.slice(0, 3).map(hexByte).join('') + (alpha === 'ff' ? '' : alpha)
}

/** A version's stored props as the controls show them. */
export function savedProps(specs, props) {
  const out = { ...(props || {}) }
  for (const spec of specs) {
    if (spec.kind === 'color' && spec.name in out) out[spec.name] = colorToHex(out[spec.name])
  }
  return out
}

/** Whether two prop values are the same: pictures by media, colors by hex. */
export function sameValue(a, b) {
  if (a === b) return true
  if (a && b && typeof a === 'object' && typeof b === 'object') return a.media_id === b.media_id
  if (typeof a === 'string' && typeof b === 'string') return /^#/.test(a) && a.toLowerCase() === b.toLowerCase()
  return false
}

function describe(spec, value) {
  if (spec.kind === 'media' || spec.kind === 'text') return null
  if (spec.kind === 'number') return String(Math.round(Number(value) * 100) / 100)
  if (spec.kind === 'color') return String(value).toUpperCase()
  return String(value)
}

/**
 * "Border 7 → 12 · Colors → Late show · Title": the note a save writes.
 * Colors that moved together onto a named palette read as the one change
 * they were.
 */
export function controlChangeNote(specs, saved, values, palettes = []) {
  const changed = specs.filter(spec => !sameValue(saved[spec.name], values[spec.name]))
  const colors = changed.filter(spec => spec.kind === 'color')
  const palette = colors.length > 1 ? matchPalette(palettes, specs, values) : null
  const parts = []
  let paletteSaid = false
  for (const spec of changed) {
    if (palette && spec.kind === 'color') {
      if (!paletteSaid) parts.push(`Colors → ${palette.name}`)
      paletteSaid = true
      continue
    }
    const from = describe(spec, saved[spec.name])
    const to = describe(spec, values[spec.name])
    parts.push(from != null && to != null ? `${spec.label} ${from} → ${to}` : spec.label)
  }
  return parts.join(' · ')
}

/**
 * The changed values only: what a preview or a save sends, laid over the
 * version's own props, and what a message's context carries.
 */
export function changedProps(specs, saved, values) {
  return Object.fromEntries(specs
    .filter(spec => !sameValue(saved[spec.name], values[spec.name]))
    .map(spec => [spec.name, values[spec.name]]))
}

// ---- pacing ------------------------------------------------------------------

/**
 * How to re-render on a change, from what previews cost (ms by long edge):
 * 'live' redraws sharp on every change, 'draft' redraws small on every change
 * and sharp at rest, 'rest' waits for the control to rest and renders once.
 * Nothing known yet: try live, and learn.
 */
export function paceFor(times, fullEdge, draftEdge = DRAFT_EDGE) {
  const full = times?.[fullEdge]
  const small = times?.[draftEdge]
  if (full == null || full <= LIVE_MS) return 'live'
  if (small == null || small <= DRAFT_LIVE_MS) return 'draft'
  return 'rest'
}

/**
 * At rest, for a program slow at any size: a small frame first is still worth
 * it when it is much the quicker of the two and nothing current is shown.
 */
export function smallFirstAtRest(times, fullEdge, showingCurrent, draftEdge = DRAFT_EDGE) {
  const small = times?.[draftEdge]
  const full = times?.[fullEdge]
  return !showingCurrent && small != null && full != null && small < full * 0.4
}

/**
 * What a preview should cost at each of these long edges, guessed from the
 * version's own render ({ ms, width, height }) by pixel count.
 */
export function estimateTimes(renderCost, edges) {
  const ms = Number(renderCost?.ms)
  const long = Math.max(Number(renderCost?.width) || 0, Number(renderCost?.height) || 0)
  if (!(ms > 0) || !(long > 0)) return {}
  return Object.fromEntries(edges.map(edge => [edge, Math.round(ms * (edge / long) ** 2)]))
}
