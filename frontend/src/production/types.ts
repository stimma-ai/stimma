// The timeline document a video's program returns, and the hand edits layered
// over it. Times are seconds. The player, the strip and the panels read only
// this document; nothing here knows how it was made.

export interface Rect { x: number; y: number; w: number; h: number }

export interface Transition {
  kind: 'cut' | 'dissolve' | 'wipe' | 'dip'
  duration: number
  color?: string
  /** The length asked for, when the transition was shortened to fit. */
  asked?: number | null
}

/** How a picture sits in its area: fit or fill, zoomed up, moved within the slack (-1..1). */
export interface Framing { mode?: 'fit' | 'fill'; zoom?: number; x?: number; y?: number }

export interface Override {
  in_delta?: number | null
  out_delta?: number | null
  dur_delta?: number | null
  crop?: { take: string; rect: Rect } | null
  transition?: Transition | null
  text?: string | null
  gain_db?: number | null
  volume_db?: number | null
  mute?: boolean | null
  /** The take the trims (and freeze) were made on. */
  trim_take?: string | null
  /** Seconds the last frame holds after the clip runs out. */
  freeze?: number | null
  speed?: number | null
  frame?: Framing | null
  hidden?: boolean | null
  /** Text: a multiplier on its size. */
  size?: number | null
  /** Text: its center, as fractions of the frame. */
  position?: [number, number] | null
  /** Text: seconds of fade in and out. */
  fade?: number | null
  fade_in?: number | null
  fade_out?: number | null
}

export type OverrideKey = keyof Override

export interface Edits {
  overrides: Record<string, Override>
  takes: Record<string, string>
  params: Record<string, unknown>
  /** The main track's order by hand; null takes it back to the program's. */
  order?: string[] | null
}

interface ItemBase {
  id: string
  label?: string | null
  track: string
  start: number
  duration: number
  line?: number | null
  edited?: string[]
  base?: Record<string, unknown> | null
  ov?: Override | null
}

export interface VisualItem extends ItemBase {
  kind: 'clip' | 'still'
  slot: string
  take: string
  media_id: number
  media_hash?: string
  src_in: number
  src_out: number
  speed: number
  hold: boolean
  crop?: Rect | null
  box?: Rect | null
  opacity?: number
  media_duration?: number | null
  has_audio?: boolean
  volume_db?: number
  mute?: boolean
  transition?: Transition | null
  out?: Transition | null
  follows?: string | null
  /** Layers: the main-track items it is shown over. */
  over?: string[]
  freeze?: number
  frame?: Framing | null
  /** The rect, in output pixels, the picture is fitted to. */
  area?: Rect | null
  /** The whole picture's rect in output pixels, which may reach past its area. */
  picture?: Rect | null
  /** The part of the source the picture shows before its area crops it. */
  source_crop?: Rect | null
  media_width?: number | null
  media_height?: number | null
}

export interface CardItem extends ItemBase {
  kind: 'card'
  color: string
  transition?: Transition | null
  out?: Transition | null
}

export interface TextItem extends ItemBase {
  kind: 'text'
  text: string
  style?: string
  over?: string[]
  image?: { key: string; width: number; height: number; bbox?: Rect | null } | null
  fade_in?: number
  fade_out?: number
  size?: number
  position?: [number, number] | null
}

export interface AudioItem extends ItemBase {
  kind: 'audio'
  slot: string
  take: string
  media_id: number
  media_hash?: string
  src_in: number
  src_out: number
  gain_db: number
  fade_in: number
  fade_out: number
  envelope: Array<{ t: number; db: number }>
  media_duration?: number | null
}

export type TimelineItem = VisualItem | CardItem | TextItem | AudioItem

export interface Track { id: string; kind: 'video' | 'text' | 'audio'; items: TimelineItem[] }

export interface Take {
  id: string
  media_id: number
  media_hash?: string
  label?: string | null
  duration?: number | null
  width?: number | null
  height?: number | null
  fps?: number | null
  has_audio?: boolean
}

export interface Slot { kind: 'clip' | 'still' | 'audio'; chosen: string; takes: Take[] }

export interface ParamOption { value: unknown; label: string }

export interface Param {
  name: string
  kind: 'number' | 'toggle' | 'choice' | 'subset'
  label?: string | null
  default: unknown
  value: unknown
  min?: number
  max?: number
  step?: number
  options?: Array<ParamOption | [unknown, string]>
  line?: number
}

export interface Timeline {
  width: number
  height: number
  fps: number
  background: string
  duration: number
  params: Param[]
  tracks: Track[]
  slots: Record<string, Slot>
  orphans: Array<{ id: string; keys: string[] }>
  warnings?: string[]
  /** Items removed by hand, in program order. */
  removed?: RemovedItem[]
  order?: { program: string[]; hand: boolean } | null
}

export interface RemovedItem { id: string; label?: string | null; kind: string; media_id?: number | null; line?: number | null }

export type TimelineResult = { ok: true; timeline: Timeline } | { ok: false; error: string; line?: number | null }
