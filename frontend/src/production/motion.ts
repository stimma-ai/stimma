// How drawn elements move, as the player shows it. Mirrors the compositor half
// of backend/productions/motion.py exactly (keyframes, easing): the exporter
// moves the same frames with the same numbers. Keyframes are [t, value, ease];
// t is seconds from the start, or before the end when negative.
import type { Motion } from './types'

export const MOVED = ['x', 'y', 'scale', 'rotation', 'opacity'] as const
export type MovedProp = typeof MOVED[number]
export const DEFAULTS: Record<string, number> = { x: 0, y: 0, scale: 1, rotation: 0, opacity: 1, blur: 0, reveal: 1, draw: 1 }

export function ease(name: string, p: number): number {
  p = p <= 0 ? 0 : p >= 1 ? 1 : p
  switch (name) {
    case 'linear': return p
    case 'in': return p * p * p
    case 'out': return 1 - (1 - p) ** 3
    case 'snappy': return 1 - (1 - p) ** 5
    case 'overshoot': { const s = 1.70158; const q = p - 1; return 1 + (s + 1) * q * q * q + s * q * q }
    case 'anticipate': { const s = 1.70158; return (s + 1) * p * p * p - s * p * p }
    default: return p < 0.5 ? 4 * p * p * p : 1 - (-2 * p + 2) ** 3 / 2
  }
}

/** Where a keyframe came from: a way in or out, or the hand. Lists changed before there were marks have none. */
export type KeyMark = 'enter' | 'exit' | 'hand'
export type Key = [number, number | string, string, KeyMark?]

/** A property's value `t` seconds into an element `dur` seconds long. */
export function valueAt(keys: Key[] | undefined, t: number, dur: number, fallback: number): number {
  if (!keys?.length) return fallback
  const ks = keys.map(k => [k[0] >= 0 ? k[0] : Math.max(0, dur + k[0]), Number(k[1]), k[2]] as [number, number, string])
    .sort((a, b) => a[0] - b[0])
  if (t <= ks[0][0]) return ks[0][1]
  for (let i = 0; i + 1 < ks.length; i++) {
    const [t0, v0] = ks[i]
    const [t1, v1, e1] = ks[i + 1]
    if (t < t1) return t1 - t0 <= 1e-9 ? v1 : v0 + (v1 - v0) * ease(e1, (t - t0) / (t1 - t0))
  }
  return ks[ks.length - 1][1]
}

export interface Moved { dx: number; dy: number; rotation: number; scale: number; opacity: number }

/** What the compositor does to an element `t` seconds into it; shifts in output pixels. */
export function movedAt(motion: Motion | null | undefined, t: number, dur: number, width: number, height: number): Moved {
  const k = motion?.keys || {}
  const v = (p: MovedProp) => valueAt(k[p] as Key[] | undefined, t, dur, DEFAULTS[p])
  // Rounded as the exporter rounds them.
  const r4 = (x: number) => Math.round(x * 1e4) / 1e4
  return {
    dx: r4(v('x') * width), dy: r4(v('y') * height), rotation: r4(v('rotation')), scale: r4(v('scale')),
    opacity: Math.min(1, Math.max(0, r4(v('opacity')))),
  }
}

export const isMoved = (m: Moved) => Math.abs(m.dx) > 1e-6 || Math.abs(m.dy) > 1e-6 || Math.abs(m.rotation) > 1e-6 || Math.abs(m.scale - 1) > 1e-6
