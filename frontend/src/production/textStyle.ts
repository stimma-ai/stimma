// The text looks as the editor shows them, and how a change of a few settings
// lands on what was already changed by hand. The server owns what a style is
// (backend/productions/looks.py); this only names and merges.
import type { TextStyle } from './types'

export const LOOKS = [
  { id: 'plain', name: 'Plain' },
  { id: 'pill', name: 'Pill' },
  { id: 'outline', name: 'Outline' },
  { id: 'neon', name: 'Neon' },
  { id: 'lower_third', name: 'Lower third' },
  { id: 'editorial', name: 'Editorial' },
  { id: 'bold_condensed', name: 'Bold condensed' },
  { id: 'poster', name: 'Poster' },
]
const OLD_LOOKS: Record<string, string> = { shadow: 'plain', box: 'pill' }

/** The look's name today, from its name now or before. */
export function styleLook(look: string | null | undefined): string {
  const l = look || 'plain'
  return OLD_LOOKS[l] || l
}

const PARTS = new Set(['stroke', 'shadow', 'box', 'glow', 'long_shadow'])

/**
 * `change` over the settings already changed by hand. A part is merged
 * setting by setting; `false` turns it off and `{}` turns it on again.
 */
export function mergeStyle(before: Partial<TextStyle>, change: Partial<TextStyle>): Partial<TextStyle> {
  const out: Record<string, unknown> = { ...before }
  for (const [k, v] of Object.entries(change)) {
    if (PARTS.has(k) && v && typeof v === 'object' && !Array.isArray(v)) {
      const was = out[k]
      out[k] = { ...(was && typeof was === 'object' ? was as object : {}), ...v }
    } else {
      out[k] = v
    }
  }
  return out as Partial<TextStyle>
}
