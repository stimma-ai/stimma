// The start and the end of a part cut off at the playhead.
import { h, type FunctionalComponent } from 'vue'

const glyph = (d: string): FunctionalComponent => () => h('svg', { viewBox: '0 0 24 24', fill: 'none', stroke: 'currentColor', 'stroke-width': 1.75, 'stroke-linecap': 'round', 'stroke-linejoin': 'round', 'aria-hidden': 'true' }, [h('path', { d })])
export const TrimStartIcon = glyph('M9 4v16M9 7h11v10H9M5 9l-2 3 2 3')
export const TrimEndIcon = glyph('M15 4v16M15 7H4v10h11M19 9l2 3-2 3')
