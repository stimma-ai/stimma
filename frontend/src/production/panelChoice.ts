// Whether the person keeps the properties open, for wide videos and for tall
// or square ones. Unset, the stage decides by the room the picture leaves.
import { reactive } from 'vue'
import { makeProfileKey } from '../utils/storageKeys'

type Shape = 'wide' | 'tall'
export const panelChoice = reactive<Partial<Record<Shape, boolean>>>({})
const key = () => makeProfileKey('video_editor_panel')

try {
  Object.assign(panelChoice, JSON.parse(localStorage.getItem(key()) || '{}'))
} catch {
  /* Nothing remembered. */
}

export function rememberPanel(shape: Shape, open: boolean) {
  panelChoice[shape] = open
  try {
    localStorage.setItem(key(), JSON.stringify(panelChoice))
  } catch {
    /* It holds until the page is reloaded. */
  }
}
